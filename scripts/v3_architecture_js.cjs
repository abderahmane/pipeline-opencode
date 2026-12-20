'use strict';
// Only the explicitly supplied trusted TypeScript compiler is loaded.
// Repository source is parsed as text, never imported or executed.
const fs = require('node:fs');
try {
  const ts = require(process.argv[2]);
  const inputs = JSON.parse(fs.readFileSync(0, 'utf8'));
  const results = inputs.map(({path, source}) => {
    const tree = ts.createSourceFile(path, source, ts.ScriptTarget.Latest, true);
    if (tree.parseDiagnostics.length) return {path, status: 'parse_error', refs: [], dynamic: 0};
    const refs = [];
    let dynamic = 0;
    function add(expr) {
      if (expr && ts.isStringLiteralLike(expr)) refs.push(expr.text);
      else dynamic++;
      if (refs.length > 20000) throw new Error('reference limit');
    }
    function visit(node) {
      if ((ts.isImportDeclaration(node) || ts.isExportDeclaration(node)) && node.moduleSpecifier) {
        add(node.moduleSpecifier);
      } else if (ts.isImportEqualsDeclaration(node) && ts.isExternalModuleReference(node.moduleReference)) {
        add(node.moduleReference.expression);
      } else if (ts.isCallExpression(node) && (node.expression.kind === ts.SyntaxKind.ImportKeyword ||
                 (ts.isIdentifier(node.expression) && node.expression.text === 'require'))) {
        add(node.arguments[0]);
      }
      ts.forEachChild(node, visit);
    }
    visit(tree);
    return {path, status: 'parsed', refs, dynamic};
  });
  process.stdout.write(JSON.stringify(results));
} catch (_) {
  process.stderr.write('JavaScript/TypeScript analysis failed\n');
  process.exitCode = 2;
}
