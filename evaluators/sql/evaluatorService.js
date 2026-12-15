import fs from 'fs';
import fsp from 'fs/promises';
import path from 'path';
import os from 'os';
import { spawn } from 'child_process';
import { fileURLToPath } from 'url';
import logger from '../../config/logger.js';
import { generateSqlFeedback } from './aiFeedback.js';
import { loadSqlSubmission } from './submissionLoader.js';
import { evaluateScoringContract } from './scoringContract.js';

import dotenv from 'dotenv';

const __dirname = path.dirname(fileURLToPath(import.meta.url));

const MAX_SQL_SIZE_BYTES = 2 * 1024 * 1024; // 2MB

/**
 * Resolves per-assignment or global SQL evaluator rollout configuration.
 * Supports instant rollback via manifest.engineVersion='legacy' or SQL_EVALUATOR_ENGINE_MODE='legacy'.
 */
export function resolveSqlEngineConfig(manifest = {}, env = process.env) {
  const raw = String(manifest?.engineVersion || env?.SQL_EVALUATOR_ENGINE_MODE || 'v2').trim().toLowerCase();
  const engineVersion = raw === 'legacy' ? 'legacy' : 'v2';
  const shadowMode = Boolean(manifest?.shadowMode || String(env?.SQL_EVALUATOR_SHADOW_MODE || '').toLowerCase() === 'true');
  return {
    engineVersion,
    rollbackActive: engineVersion === 'legacy',
    shadowMode,
  };
}

/**
 * Computes official SQL score strictly based on verified deterministic sandbox test results.
 * AI pedagogical feedback explains mistakes and provides learning guidance,
 * but never fabricates or inflates official correctness marks.
 */
/**
 * Applies bounded SQL AI Teacher arbitration on top of the deterministic scoring contract.
 * Never overrides EVALUATION_ERROR, NOT_EVALUABLE, or security-blocked submissions.
 */
export function applySqlAiArbitration({
  contractResult,
  aiResult,
  policyBlocked = false,
  arbitrationEnabled = true,
  maxDelta = null,
}) {
  const engineScore = contractResult?.final_score ?? null;
  const evalStatus = contractResult?.evaluation_status;
  if (
    !arbitrationEnabled ||
    policyBlocked ||
    engineScore === null ||
    evalStatus === 'EVALUATION_ERROR' ||
    evalStatus === 'NOT_EVALUABLE' ||
    !aiResult ||
    typeof aiResult.final_score !== 'number' ||
    !Number.isFinite(aiResult.final_score)
  ) {
    return {
      finalScore: engineScore,
      engineScore,
      aiAdjustment: 0,
      arbitrationAdjustments: [],
      flaggedForReview: false,
      criteriaResults: contractResult?.criteria_results || [],
    };
  }

  let rawDelta = Math.round((aiResult.final_score - engineScore) * 100) / 100;
  let flaggedForReview = Math.abs(rawDelta) > 20;
  let finalScore = Math.min(100, Math.max(0, Math.round(aiResult.final_score * 100) / 100));

  if (typeof maxDelta === 'number' && Number.isFinite(maxDelta) && maxDelta > 0 && Math.abs(rawDelta) > maxDelta) {
    rawDelta = Math.sign(rawDelta) * maxDelta;
    finalScore = Math.min(100, Math.max(0, Math.round((engineScore + rawDelta) * 100) / 100));
    flaggedForReview = true;
  }

  const aiBreakdown = Array.isArray(aiResult.breakdown) ? aiResult.breakdown : [];
  const updatedCriteria = (contractResult?.criteria_results || []).map((c, idx) => {
    const match = aiBreakdown.find((b) =>
      (b.criterion_id && b.criterion_id === c.criterion_id) ||
      (b.item || '').toLowerCase().trim() === (c.title || '').toLowerCase().trim()
    ) || aiBreakdown[idx];
    if (!match || typeof match.awarded !== 'number' || !Number.isFinite(match.awarded)) {
      return c;
    }
    const clamped = Math.max(0, Math.min(c.max_marks, Math.round(match.awarded * 100) / 100));
    return { ...c, earned_marks: clamped };
  });

  if (updatedCriteria.length > 0 && !(typeof maxDelta === 'number' && Number.isFinite(maxDelta) && maxDelta > 0 && Math.abs(aiResult.final_score - engineScore) > maxDelta)) {
    finalScore = Math.min(100, Math.max(0, Math.round(updatedCriteria.reduce((s, c) => s + (Number(c.earned_marks) || 0), 0) * 100) / 100));
  }

  return {
    finalScore,
    engineScore,
    aiAdjustment: Math.round((finalScore - engineScore) * 100) / 100,
    arbitrationAdjustments: Array.isArray(aiResult.arbitration_adjustments) ? aiResult.arbitration_adjustments : [],
    flaggedForReview,
    criteriaResults: updatedCriteria,
  };
}

export function computeSqlFinalScore({ deterministicScore = 0, pedagogicalScore = 0, hasTestResults = false, policyBlocked = false }) {
  if (policyBlocked) {
    return 0;
  }
  if (deterministicScore === null || deterministicScore === undefined) {
    return null;
  }
  if (deterministicScore > 0) {
    return Math.max(0, Math.min(100, Math.round(deterministicScore * 100) / 100));
  }
  return 0;
}

/**
 * Spawns the Python SQL execution engine as a child process.
 * Communication is strictly via JSON over stdin/stdout — student SQL is
 * NEVER passed as a CLI argument (prevents shell interpolation attacks).
 *
 * @param {object} enginePayload - The JSON contract to send to sql_runner.py
 * @param {number} timeoutMs     - Hard kill timeout for the child process
 * @returns {Promise<object>}    - Parsed JSON response from the Python engine
 */
async function runPythonEngine(enginePayload, timeoutMs = 90000) {
  dotenv.config(); // Reload .env dynamically so newly configured PG credentials are active
  const pythonBin = process.env.PYTHON_BIN || (process.platform === 'win32' ? 'python' : 'python3');
  const runnerScript = path.resolve(__dirname, 'engine', 'sql_runner.py');

  if (!fs.existsSync(runnerScript)) {
    throw new Error(`SQL engine script not found at: ${runnerScript}`);
  }

  return new Promise((resolve, reject) => {
    const child = spawn(pythonBin, [runnerScript], {
      stdio: ['pipe', 'pipe', 'pipe'],
      timeout: timeoutMs,
      env: {
        ...process.env,
        PYTHONUNBUFFERED: '1'
      }
    });

    let stdout = '';
    let stderr = '';

    child.stdout.on('data', (chunk) => {
      stdout += chunk.toString();
    });

    child.stderr.on('data', (chunk) => {
      stderr += chunk.toString();
    });

    child.on('error', (err) => {
      reject(new Error(`Python engine spawn error: ${err.message}`));
    });

    child.on('close', (code, signal) => {
      if (code !== 0) {
        if (code === null || signal === 'SIGTERM') {
          reject(new Error(`EVALUATION_PROCESS_TIMEOUT: Python engine was terminated after ${timeoutMs}ms (code null, signal ${signal || 'SIGTERM'}). Infrastructure database latency or pool congestion exceeded process limit.`));
          return;
        }
        const errMsg = stderr.trim() || `Python engine exited with code ${code}`;
        reject(new Error(errMsg));
        return;
      }

      try {
        const result = JSON.parse(stdout);
        resolve(result);
      } catch (parseErr) {
        reject(new Error(`Failed to parse Python engine output: ${parseErr.message}. Raw stdout: ${stdout.slice(0, 500)}`));
      }
    });

    // Write the JSON payload to stdin and close the stream
    const payloadStr = JSON.stringify(enginePayload);
    child.stdin.write(payloadStr);
    child.stdin.end();
  });
}

/**
 * Main evaluation orchestrator for SQL submissions.
 * Follows the same lifecycle pattern as evaluateExcelSubmission:
 *   1. Ingest submission (sqlText / ideFiles / URL download)
 *   2. Build engine payload with manifest, student SQL, and job metadata
 *   3. Spawn Python engine for AST validation, sandboxed execution, and deterministic scoring
 *   4. Generate AI feedback from verified test evidence (DB connection already released by engine)
 *   5. Return unified result payload for BullMQ persistence
 *
 * @param {object} jobData - The job payload from BullMQ
 * @param {string} jobId   - The BullMQ job ID
 * @returns {Promise<object>} - Evaluation results with score, feedback, and test evidence
 */
export async function evaluateSqlSubmission(jobData, jobId) {
  const startTime = Date.now();

  // Extract fields from job payload (matches evaluationRouter.js forwarding)
  const submission = jobData.submission || {};
  const manifest = jobData.manifest || jobData.testCases || {};
  const rubric = jobData.rubric || {};
  const assignmentInstructions = jobData.assignmentInstructions || jobData.description || submission.description || '';
  const sqlText = jobData.sqlText || submission.sqlText;
  const ideFiles = jobData.ideFiles || submission.ideFiles;
  const fileUrl = jobData.fileUrl || submission.submission_file_url || submission.submission_link || submission.repoUrl;

  const tempWorkspace = await fsp.mkdtemp(path.join(os.tmpdir(), `eval-sql-${jobId || Date.now()}-`));

  try {
    // ── Phase 1: Ingest student SQL ─────────────────────────────────────
    let studentSql;
    try {
      studentSql = await loadSqlSubmission({
        sqlText,
        ideFiles,
        fileUrl,
        tempWorkspace,
        maxSizeBytes: MAX_SQL_SIZE_BYTES,
        assignmentTitle: jobData.assignmentTitle || '',
        manifest,
      });
    } catch (ingestErr) {
      logger.warn(`[SqlEvaluator] Failed to ingest student SQL for Job ${jobId}: ${ingestErr.message}`);
      if (String(ingestErr.message || '').startsWith('NOT_EVALUABLE:')) {
        const cleanMsg = String(ingestErr.message).replace(/^NOT_EVALUABLE:\s*/, '');
        return {
          contract_version: '2.0',
          score: null,
          feedback: {
            summary: cleanMsg,
            strengths: [],
            issues: [cleanMsg],
            breakdown: []
          },
          rubricFeedback: null,
          criteria_results: [],
          rubric_breakdown: {},
          test_results: [],
          ast_analysis: {},
          execution_metrics: {},
          evaluation_status: 'NOT_EVALUABLE',
          durationMs: Date.now() - startTime
        };
      }
      throw ingestErr;
    }

    if (!studentSql || studentSql.trim().length === 0) {
      logger.warn(`[SqlEvaluator] No SQL content found for Job ${jobId}`);
      const emptyMsg = 'Your assignment submission is empty — no executable SQL statements were found. Please upload a valid .sql file or paste your SQL queries and re-submit.';
      return {
        contract_version: '2.0',
        score: 0,
        feedback: {
          summary: emptyMsg,
          strengths: [],
          issues: [emptyMsg],
          breakdown: []
        },
        rubricFeedback: null,
        criteria_results: [],
        rubric_breakdown: {},
        test_results: [],
        ast_analysis: { validSyntax: false, statementTypes: [] },
        execution_metrics: {},
        evaluation_status: 'NOT_EVALUABLE',
        durationMs: Date.now() - startTime
      };
    }

    // ── Phase 2: Build engine payload (explicit mode, no keyword guessing) ──
    const totalDeadlineMs = Number(process.env.SQL_EVAL_DEADLINE_MS) || 85000;
    const deadlineAt = startTime + totalDeadlineMs;
    const mode = manifest.mode || (manifest.referenceScript ? 'script' : 'query_only');

    const enginePayload = {
      contractVersion: '1.0',
      jobId: String(jobId),
      mode,
      studentSql,
      manifest
    };

    // ── Phase 3: Execute Python engine ──────────────────────────────────
    let engineResult;
    try {
      const pythonBudgetMs = Math.min(60000, Math.max(10000, deadlineAt - Date.now() - 15000));
      engineResult = await runPythonEngine(enginePayload, pythonBudgetMs);
    } catch (engineErr) {
      logger.error(`[SqlEvaluator] Engine error for Job ${jobId}: ${engineErr.message}`);

      // Distinguish infrastructure failures from student errors
      const msg = engineErr.message.toLowerCase();
      const isInfraError = msg.includes('connection') ||
                           msg.includes('timeout') ||
                           msg.includes('code null') ||
                           msg.includes('evaluation_process_timeout') ||
                           msg.includes('neither psycopg nor psycopg2') ||
                           msg.includes('spawn error');

      if (isInfraError) {
        // Let BullMQ retry — do NOT give the student a 0
        throw engineErr;
      }

      // Student-caused error (syntax, policy violation) — return completed with deductions
      return {
        score: 0,
        feedback: {
          summary: `SQL evaluation encountered an error: ${engineErr.message}`,
          strengths: [],
          issues: [engineErr.message],
          breakdown: []
        },
        evaluation_status: 'COMPLETED',
        test_results: [],
        durationMs: Date.now() - startTime
      };
    }

    if (engineResult.status === 'EVALUATION_ERROR' || engineResult.errorCategory === 'NOT_EVALUABLE') {
      const mappedStatus = engineResult.errorCategory === 'NOT_EVALUABLE' ? 'NOT_EVALUABLE' : 'EVALUATION_ERROR';
      return {
        contract_version: '2.0',
        score: null,
        feedback: {
          summary: engineResult.error || 'Evaluation configuration error: missing reference configuration.',
          strengths: [],
          issues: (engineResult.testResults || []).map((t) => t.reason).filter(Boolean),
          breakdown: []
        },
        rubricFeedback: null,
        rubric_breakdown: engineResult.rubricBreakdown || {},
        test_results: engineResult.testResults || [],
        ast_analysis: engineResult.astAnalysis || {},
        execution_metrics: engineResult.executionMetrics || {},
        evaluation_status: mappedStatus,
        error_category: engineResult.errorCategory || 'INFRA',
        durationMs: Date.now() - startTime
      };
    }

    // ── Phase 4: Criterion-First Deterministic Scoring ──────────────────
    const contractResult = evaluateScoringContract(rubric, engineResult, {
      legacyScoring: Boolean(manifest.legacyScoring),
      scaleLegacyTo100: Boolean(manifest.scaleLegacyTo100),
    });
    if (contractResult.evaluation_status === 'EVALUATION_ERROR') {
      return {
        contract_version: '2.0',
        score: null,
        feedback: {
          summary: contractResult.error || 'Rubric/test configuration error.',
          strengths: [],
          issues: [contractResult.error || 'Invalid rubric configuration.'],
          breakdown: []
        },
        rubricFeedback: null,
        rubric_breakdown: engineResult.rubricBreakdown || {},
        test_results: engineResult.testResults || [],
        ast_analysis: engineResult.astAnalysis || {},
        execution_metrics: engineResult.executionMetrics || {},
        evaluation_status: 'EVALUATION_ERROR',
        error_category: contractResult.error_category || 'CONFIGURATION',
        durationMs: Date.now() - startTime
      };
    }
    const deterministicScore = contractResult.final_score ?? 0;

    // ── Phase 5: Option A — Engine Marks, AI Explains ───────────────────
    const isAiArbitrationEnabled = process.env.SQL_AI_ARBITRATION_ENABLED === 'true';
    const maxDeltaEnv = process.env.SQL_AI_ARBITRATION_MAX_DELTA ? Number(process.env.SQL_AI_ARBITRATION_MAX_DELTA) : null;
    const forbiddenList = engineResult?.astAnalysis?.forbiddenDetected || engineResult?.astAnalysis?.forbidden_detected || [];
    const policyBlocked = forbiddenList.some((f) =>
      f.includes('FORBIDDEN_IDENTIFIER') || f.includes('FORBIDDEN_TOKEN') || f.includes('PAYLOAD_TOO_LARGE')
    );

    let feedback;
    let aiResult = null;
    try {
      const remainingMs = deadlineAt - Date.now() - 2000;
      const aiTimeoutMs = Math.max(5000, Math.min(Number(process.env.SQL_AI_TIMEOUT_MS) || 30000, remainingMs));
      const aiTimeout = new Promise((resolve) => setTimeout(() => resolve(null), aiTimeoutMs));
      const enrichedEngine = {
        ...engineResult,
        deterministicScore,
        criteriaResults: contractResult.criteria_results,
        skipArbitration: !isAiArbitrationEnabled || policyBlocked,
      };
      aiResult = await Promise.race([generateSqlFeedback(enrichedEngine, rubric, assignmentInstructions), aiTimeout]);
      feedback = aiResult || await generateSqlFeedback({ ...enrichedEngine, skipAi: true }, rubric, assignmentInstructions);
    } catch (fbErr) {
      logger.warn(`[SqlEvaluator] Feedback generation failed, falling back to deterministic: ${fbErr.message}`);
      feedback = {
        summary: `SQL evaluated with a score of ${deterministicScore}/100.`,
        strengths: (engineResult.testResults || []).filter((t) => t.passed).map((t) => `${t.name}: Passed`),
        issues: (engineResult.testResults || []).filter((t) => !t.passed).map((t) => `${t.name}: ${t.reason}`),
        breakdown: contractResult.criteria_results.map((c) => ({
          criterion_id: c.criterion_id,
          item: c.title,
          awarded: c.earned_marks,
          max: c.max_marks,
          reason: c.deduction_reasons[0] || c.evidence[0] || 'Evaluated deterministically.',
        })),
      };
    }

    const arbitration = applySqlAiArbitration({
      contractResult,
      aiResult,
      policyBlocked,
      arbitrationEnabled: isAiArbitrationEnabled,
      maxDelta: maxDeltaEnv,
    });
    const finalScore = arbitration.finalScore;

    const engineConfig = resolveSqlEngineConfig(manifest);
    const durationMs = Date.now() - startTime;

    logger.info(`[SqlEvaluator] Completed Job ${jobId} engine=${engineConfig.engineVersion} status=${contractResult.evaluation_status} score=${finalScore} (draft=${arbitration.engineScore}, ai_adj=${arbitration.aiAdjustment}) durationMs=${durationMs}`);

    return {
      contract_version: engineConfig.rollbackActive ? '1.0-legacy' : '2.0',
      score: finalScore,
      engine_score: arbitration.engineScore,
      ai_adjustment: arbitration.aiAdjustment,
      arbitration_adjustments: arbitration.arbitrationAdjustments,
      flagged_for_review: arbitration.flaggedForReview,
      feedback,
      rubricFeedback: feedback,
      criteria_results: arbitration.criteriaResults,
      rubric_breakdown: engineResult.rubricBreakdown || {},
      test_results: engineResult.testResults || [],
      ast_analysis: engineResult.astAnalysis || {},
      execution_metrics: { ...(engineResult.executionMetrics || {}), engineConfig },
      evaluation_status: contractResult.evaluation_status,
      durationMs
    };
  } finally {
    // Clean up temporary workspace
    try {
      await fsp.rm(tempWorkspace, { recursive: true, force: true });
    } catch (cleanupErr) {
      logger.warn(`Failed to clean up temp directory ${tempWorkspace}: ${cleanupErr.message}`);
    }
  }
}

/**
 * Sweeps orphaned ephemeral PostgreSQL schemas left behind by killed processes.
 * Runs during worker startup.
 */
export async function sweepOrphanedSchemas() {
  const pythonBin = process.env.PYTHON_BIN || (process.platform === 'win32' ? 'python' : 'python3');
  const cleanerScript = path.resolve(__dirname, 'engine', 'schema_cleaner.py');
  if (!fs.existsSync(cleanerScript)) return;

  return new Promise((resolve) => {
    const child = spawn(pythonBin, [cleanerScript], {
      stdio: ['ignore', 'pipe', 'pipe'],
      timeout: 15000,
      env: { ...process.env, PYTHONUNBUFFERED: '1' }
    });
    let out = '';
    child.stdout?.on('data', (d) => { out += d.toString(); });
    child.on('close', () => {
      if (out.trim()) logger.info(`[SchemaClean] ${out.trim()}`);
      resolve();
    });
    child.on('error', (err) => {
      logger.warn(`[SchemaClean] Sweep notice: ${err.message}`);
      resolve();
    });
  });
}

