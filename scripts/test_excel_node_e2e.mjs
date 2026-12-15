/**
 * Full End-to-End Test for Excel Evaluator Service (Node.js -> Python Engine -> AI Layer -> Report Contract)
 * Verifies the entire pipeline:
 * 1. Creates a real student spreadsheet.
 * 2. Invokes evaluateExcelSubmission(jobData, jobId).
 * 3. Inspects recalculation, assertions, score determinism, typo tolerance, formula partial credit, and AI arbitration cap.
 */

import fs from 'fs';
import fsp from 'fs/promises';
import path from 'path';
import os from 'os';
import assert from 'node:assert';
import { execSync } from 'child_process';
import { evaluateExcelSubmission } from '../evaluators/excel/evaluatorService.js';

async function runEndToEnd() {
  console.log('🚀 Starting Full End-to-End Excel Evaluation Pipeline Test...\n');

  const tmpDir = await fsp.mkdtemp(path.join(os.tmpdir(), 'test-excel-e2e-'));
  const testWorkbookPath = path.join(tmpDir, 'student_submission.xlsx');

  try {
    // Step 1: Create an actual test workbook with openpyxl
    console.log('Step 1: Generating real test workbook with openpyxl...');
    const genScriptPath = path.join(tmpDir, 'gen.py');
    const pythonScript = `
import openpyxl

wb = openpyxl.Workbook()
ws = wb.active
ws.title = "Sales"

ws["A1"] = "Customer"
ws["B1"] = "Amount"
ws["C1"] = "Tax"

# Row 2: Typo tolerance check ("Acme Crop" instead of "Acme Corp")
ws["A2"] = "Acme Crop"
ws["B2"] = 1000
ws["C2"] = "=B2*0.1"

# Row 3: Standard correct row
ws["A3"] = "Beta Tech"
ws["B3"] = 2000
ws["C3"] = "=B3*0.1"

# Row 4: Static value instead of formula
ws["A4"] = "Gamma Inc"
ws["B4"] = 3000
ws["C4"] = 300

wb.save(r"${testWorkbookPath}")
`;
    await fsp.writeFile(genScriptPath, pythonScript, 'utf8');
    execSync(`python "${genScriptPath}"`);
    assert.ok(fs.existsSync(testWorkbookPath), 'Generated workbook must exist on disk');
    console.log('  ✓ Workbook generated successfully at:', testWorkbookPath);

    // Step 2: Prepare Job Payload
    console.log('\nStep 2: Preparing job payload with rubric and test cases...');
    const jobData = {
      filePath: testWorkbookPath,
      assignmentTitle: "Q4 Financial Modeling Assessment",
      rubric: {
        criteria: [
          { name: "Customer Verification", weight: 30 },
          { name: "Tax Formula Calculation", weight: 40 },
          { name: "Revenue Values", weight: 30 }
        ]
      },
      testCases: [
        {
          id: "tc_customer",
          criterion: "Customer Verification",
          type: "value_check",
          cell: "A2",
          expectedValue: "Acme Corp" // Typo tolerance test
        },
        {
          id: "tc_tax_formulas",
          criterion: "Tax Formula Calculation",
          type: "formula_range_check",
          range: "C2:C4",
          formula: "=B2*0.1"
        },
        {
          id: "tc_revenue",
          criterion: "Revenue Values",
          type: "value_check",
          cell: "B4",
          expectedValue: 3000
        }
      ]
    };

    // Step 3: Run evaluateExcelSubmission
    console.log('\nStep 3: Executing evaluateExcelSubmission()...');
    const startTime = Date.now();
    const result = await evaluateExcelSubmission(jobData, 'test-e2e-job-1');
    const elapsed = Date.now() - startTime;

    console.log(`  ✓ Evaluation completed in ${elapsed}ms!`);

    // Step 4: Validate Contract and Remediations
    console.log('\nStep 4: Validating output report against senior review specifications...');

    console.log('  Result Score:', result.score);
    console.log('  Engine Score:', result.engine_score);
    console.log('  AI Adjustment:', result.ai_adjustment);
    console.log('  Evaluation Status:', result.evaluation_status);
    console.log('  Detection Errors Count:', result.detection_errors?.length ?? 0);
    console.log('  Rubric Breakdown:', JSON.stringify(result.rubric_breakdown));

    // 1. Structure checks
    assert.ok(typeof result.score === 'number', 'result.score must be a number');
    assert.ok(typeof result.engine_score === 'number', 'result.engine_score must be a number');
    assert.ok(typeof result.ai_adjustment === 'number', 'result.ai_adjustment must be a number');
    assert.ok(Array.isArray(result.detection_errors), 'result.detection_errors must be an array');
    assert.ok(Array.isArray(result.assertion_results), 'result.assertion_results must be an array');
    console.log('  ✓ Contract schema validated.');

    // 2. Typo tolerance check
    const tcCustomer = result.assertion_results.find(a => a.id === 'tc_customer');
    assert.ok(tcCustomer, 'tc_customer assertion must exist');
    assert.strictEqual(tcCustomer.passed, true, 'Acme Crop must pass typo tolerance for Acme Corp');
    assert.strictEqual(tcCustomer.typo_tolerated, true, 'typo_tolerated must be true');
    console.log('  ✓ Typo tolerance remediation verified.');

    // 3. Formula partial credit check (no cliff)
    const tcTax = result.assertion_results.find(a => a.id === 'tc_tax_formulas');
    assert.ok(tcTax, 'tc_tax_formulas assertion must exist');
    assert.strictEqual(tcTax.passed, false, 'tc_tax_formulas must not pass completely (2/3 cells)');
    assert.strictEqual(tcTax.passedCells, 2);
    assert.strictEqual(tcTax.totalCells, 3);
    assert.strictEqual(tcTax.score, 0.6667, 'Proportional credit factor 2/3 must be 0.6667');
    console.log('  ✓ Proportional formula credit without cliff verified.');

    // 4. Value check
    const tcRevenue = result.assertion_results.find(a => a.id === 'tc_revenue');
    assert.ok(tcRevenue, 'tc_revenue assertion must exist');
    assert.strictEqual(tcRevenue.passed, true);
    console.log('  ✓ Value check verified.');

    // 5. Score arithmetic check:
    // Customer: 30 pts
    // Tax formulas: 40 * (2/3) = 26.67 pts
    // Revenue: 30 pts
    // Total deterministic engine score = 86.67
    assert.strictEqual(result.engine_score, 86.67, 'Engine score must be 86.67');
    // Final score must be within ±10 of engine score
    assert.ok(Math.abs(result.score - result.engine_score) <= 10.0, 'AI adjustment must not exceed ±10');
    console.log('  ✓ AI score arbitration adjustment cap (±10) verified.');

    console.log('\n======================================================');
    console.log('🎉 FULL END-TO-END PIPELINE VERIFICATION PASSED 100%!');
    console.log('======================================================\n');
  } finally {
    try {
      await fsp.rm(tmpDir, { recursive: true, force: true });
    } catch {}
  }
}

runEndToEnd().catch(err => {
  console.error('\n❌ E2E TEST FAILED:', err);
  process.exit(1);
});
