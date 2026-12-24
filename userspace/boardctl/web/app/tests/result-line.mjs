// Ends every vitest run with one line: ✅ <n> passed  |  ❌ <n> failed
// The counts are vitest's own test states. A file or a hook that breaks counts as failed. A skipped test is in neither.
export default class ResultLine {
  onTestRunEnd(modules, errors) {
    let passed = 0;
    let failed = errors.length;
    for (const module of modules) {
      failed += module.errors().length;
      for (const suite of module.children.allSuites()) failed += suite.errors().length;
      for (const test of module.children.allTests()) {
        const { state } = test.result();
        if (state === "passed") passed += 1;
        if (state === "failed") failed += 1;
      }
    }
    // After the summary: vitest's own reporter prints it in this same event, before a reporter listed later.
    console.log(`✅ ${passed} passed  |  ❌ ${failed} failed`);
  }
}
