/**
 * scoringContract.js — Deterministic Criterion-First SQL Scoring Contract (Phase 2).
 *
 * Guarantees:
 *   1. Integer subunit arithmetic (100 subunits = 1.00 mark) eliminates float drift.
 *   2. final_score === sum(criterion.earned_marks) with ZERO remainder adjustments.
 *   3. Criteria bind to tests via explicit criterion_id / test_ids (no fuzzy name/index guessing
 *      when v2 IDs are present; legacy v1 compatibility adapter handles unannotated rubrics).
 *   4. AI feedback never computes, overrides, inflates, or caps numeric marks.
 */

const SUBUNITS = 100;

export function toSubunits(marks) {
  const num = Number(marks);
  if (!Number.isFinite(num)) return 0;
  return Math.round(num * SUBUNITS);
}

export function fromSubunits(subunits) {
  return Math.round(Number(subunits) || 0) / SUBUNITS;
}

export function validateRubricSum(rubric, expectedTotal = 100) {
  const criteria = Array.isArray(rubric?.criteria) ? rubric.criteria : [];
  if (criteria.length === 0) {
    return { valid: false, total: 0, error: 'Rubric must contain at least one criterion.' };
  }
  const totalSubunits = criteria.reduce((sum, c) => sum + toSubunits(c.max_marks ?? c.weight ?? 0), 0);
  const total = fromSubunits(totalSubunits);
  const valid = totalSubunits === toSubunits(expectedTotal);
  return {
    valid,
    total,
    error: valid ? null : `Rubric weights sum to ${total}, expected ${expectedTotal}.`,
  };
}

function evaluateAssertionsForCriterion(criterion, linkedTests) {
  if (String(criterion.scoring_policy || '').toUpperCase() === 'MANUAL_REVIEW') {
    return {
      status: 'MANUAL_REVIEW',
      earnedSubunits: null,
      evidence: [],
      deductionReasons: ['Explicitly marked for manual facilitator review.'],
    };
  }

  if (!linkedTests || linkedTests.length === 0) {
    return {
      status: 'MANUAL_REVIEW_REQUIRED',
      earnedSubunits: 0,
      evidence: [],
      deductionReasons: ['No mapped test cases executed for this criterion.'],
    };
  }

  const applicableTests = linkedTests.filter((t) => t.applicability !== 'NOT_APPLICABLE');
  if (applicableTests.length === 0) {
    return {
      status: 'NOT_APPLICABLE',
      earnedSubunits: toSubunits(criterion.max_marks),
      evidence: ['Not applicable to this assignment; full criterion credit preserved.'],
      deductionReasons: [],
    };
  }

  // If any linked test hit infra/config error or was skipped, do not fabricate a 0 score
  const errored = applicableTests.filter((t) =>
    t.status === 'ERROR' ||
    t.mismatchDetails?.error === 'EVALUATION_CONFIGURATION_ERROR' ||
    t.mismatchDetails?.error === 'EVALUATION_INFRA_ERROR' ||
    t.mismatchDetails?.error === 'EVALUATION_SECURITY_POLICY_ERROR'
  );
  if (errored.length > 0 && errored.length === applicableTests.length) {
    return {
      status: 'ERROR',
      earnedSubunits: null,
      evidence: [],
      deductionReasons: errored.map((t) => t.reason || 'Test execution error'),
    };
  }

  const maxSub = toSubunits(criterion.max_marks);
  const policy = criterion.scoring_policy || 'weighted_assertions';
  const assertions = [];

  for (const t of applicableTests) {
    if (Array.isArray(t.assertions) && t.assertions.length > 0) {
      for (const a of t.assertions) {
        assertions.push({
          passed: Boolean(a.passed),
          required: Boolean(a.required),
          weight: Number(a.weight ?? 1),
          evidence: a.evidence || t.reason || '',
          reason: a.reason || t.reason || '',
        });
      }
    } else {
      const ratio = typeof t.score_factor === 'number'
        ? Math.max(0, Math.min(1, t.score_factor))
        : (t.passed ? 1 : (Number(t.weight) > 0 && typeof t.score === 'number' ? Math.max(0, Math.min(1, t.score / t.weight)) : 0));
      assertions.push({
        passed: Boolean(t.passed),
        required: Boolean(t.required),
        weight: Number(t.weight ?? 1) || 1,
        ratio,
        evidence: t.passed ? (t.reason || `${t.name}: Passed`) : '',
        reason: t.passed ? '' : (t.reason || `${t.name}: Failed`),
      });
    }
  }

  const evidence = assertions.map((a) => a.evidence).filter(Boolean);
  const deductionReasons = assertions.map((a) => a.reason).filter(Boolean);
  const requiredFailed = assertions.some((a) => a.required && !a.passed);

  let earnedSubunits = 0;
  if (policy === 'all_or_nothing') {
    const allPassed = assertions.every((a) => a.passed);
    earnedSubunits = allPassed ? maxSub : 0;
  } else if (policy === 'partial_credit_capped' && requiredFailed) {
    earnedSubunits = 0;
  } else {
    const totalW = assertions.reduce((s, a) => s + a.weight, 0) || 1;
    const earnedW = assertions.reduce((s, a) => {
      const r = typeof a.ratio === 'number' ? a.ratio : (a.passed ? 1 : 0);
      return s + a.weight * r;
    }, 0);
    earnedSubunits = Math.round((maxSub * earnedW) / totalW);
  }

  earnedSubunits = Math.max(0, Math.min(maxSub, earnedSubunits));
  return {
    status: earnedSubunits === maxSub ? 'PASSED' : 'FAILED',
    earnedSubunits,
    evidence,
    deductionReasons,
  };
}

/**
 * Computes criterion-level and final scores strictly from deterministic test evidence.
 *
 * @param {object} rubric
 * @param {object} engineResult
 * @param {object} opts - { scaleLegacyTo100?: boolean }
 */
export function evaluateScoringContract(rubric, engineResult, opts = {}) {
  const criteria = Array.isArray(rubric?.criteria) ? rubric.criteria : [];
  const testResults = Array.isArray(engineResult?.testResults) ? engineResult.testResults : [];

  if (engineResult?.status === 'EVALUATION_ERROR' || engineResult?.status === 'NOT_EVALUABLE') {
    return {
      contract_version: '2.0',
      evaluation_status: engineResult.status,
      final_score: null,
      criteria_results: criteria.map((c, idx) => ({
        criterion_id: c.criterion_id || c.id || `crit_${idx + 1}`,
        title: c.name || `Criterion ${idx + 1}`,
        max_marks: Number(c.max_marks ?? c.weight ?? 0),
        earned_marks: null,
        supporting_test_ids: Array.isArray(c.test_ids) ? c.test_ids : [],
        scoring_policy: c.scoring_policy || 'weighted_assertions',
        status: 'ERROR',
        evidence: [],
        deduction_reasons: [engineResult.error || 'Evaluation could not complete.'],
      })),
    };
  }

  if (criteria.length > 0 && !opts.legacyScoring && !opts.scaleLegacyTo100) {
    const sumCheck = validateRubricSum(rubric, 100);
    if (!sumCheck.valid) {
      return {
        contract_version: '2.0',
        evaluation_status: 'EVALUATION_ERROR',
        error_category: 'CONFIGURATION',
        error: sumCheck.error,
        final_score: null,
        criteria_results: [],
      };
    }
  }

  // Handle legacy 130-point rubrics via explicit pre-grading scaling only when requested
  const rawTotalSub = criteria.reduce((s, c) => s + toSubunits(c.max_marks ?? c.weight ?? 0), 0);
  const shouldScale = Boolean(opts.scaleLegacyTo100 && rawTotalSub > 0 && rawTotalSub !== toSubunits(100));

  const normalizedCriteria = criteria.map((c, idx) => {
    const rawMax = Number(c.max_marks ?? c.weight ?? 0);
    const scaledMax = shouldScale
      ? fromSubunits(Math.round((toSubunits(rawMax) * toSubunits(100)) / rawTotalSub))
      : rawMax;
    return {
      criterion_id: c.criterion_id || c.id || `crit_${idx + 1}`,
      title: c.name || `Criterion ${idx + 1}`,
      max_marks: scaledMax,
      test_ids: Array.isArray(c.test_ids) ? c.test_ids : null,
      scoring_policy: c.scoring_policy || 'weighted_assertions',
    };
  });

  // Fallback when rubric has no criteria configured
  if (normalizedCriteria.length === 0) {
    const fallbackTests = testResults.map((t, idx) => ({
      ...t,
      test_id: t.test_id || `tc_${idx + 1}`,
    }));
    const totW = fallbackTests.reduce((s, t) => s + (Number(t.weight) || 1), 0) || 1;
    const earnedSub = Math.round(
      (toSubunits(100) * fallbackTests.reduce((s, t) => s + (Number(t.score) || 0), 0)) / totW
    );
    return {
      contract_version: '2.0',
      evaluation_status: 'COMPLETED',
      final_score: fromSubunits(Math.max(0, Math.min(toSubunits(100), earnedSub))),
      criteria_results: [],
    };
  }

  const hasExplicitIds =
    normalizedCriteria.some((c) => Array.isArray(c.test_ids) && c.test_ids.length > 0) ||
    testResults.some((t) => Boolean(t.criterion_id));

  const criteriaResults = [];
  let totalEarnedSubunits = 0;

  for (let idx = 0; idx < normalizedCriteria.length; idx++) {
    const c = normalizedCriteria[idx];
    let linkedTests = [];

    if (hasExplicitIds) {
      linkedTests = testResults.filter(
        (t) =>
          (t.criterion_id && t.criterion_id === c.criterion_id) ||
          (Array.isArray(c.test_ids) && t.test_id && c.test_ids.includes(t.test_id))
      );
    } else {
      // Legacy v1 compatibility: exact name match, or distribute all tests when no per-criterion test exists
      const cLower = c.title.toLowerCase().trim();
      const nameMatched = testResults.filter((t) => (t.name || '').toLowerCase().trim() === cLower);
      linkedTests = nameMatched.length > 0 ? nameMatched : testResults;
    }

    const evalOut = evaluateAssertionsForCriterion(c, linkedTests);
    if (evalOut.earnedSubunits !== null) {
      totalEarnedSubunits += evalOut.earnedSubunits;
    }

    criteriaResults.push({
      criterion_id: c.criterion_id,
      title: c.title,
      max_marks: c.max_marks,
      earned_marks: evalOut.earnedSubunits !== null ? fromSubunits(evalOut.earnedSubunits) : null,
      supporting_test_ids: linkedTests.map((t, i) => t.test_id || t.name || `tc_${i + 1}`),
      scoring_policy: c.scoring_policy,
      status: evalOut.status,
      evidence: evalOut.evidence,
      deduction_reasons: evalOut.deductionReasons,
    });
  }

  const allErrored = criteriaResults.length > 0 && criteriaResults.every((c) => c.status === 'ERROR');
  if (allErrored) {
    return {
      contract_version: '2.0',
      evaluation_status: 'EVALUATION_ERROR',
      final_score: null,
      criteria_results: criteriaResults,
    };
  }

  return {
    contract_version: '2.0',
    evaluation_status: 'COMPLETED',
    final_score: fromSubunits(totalEarnedSubunits),
    criteria_results: criteriaResults,
  };
}
