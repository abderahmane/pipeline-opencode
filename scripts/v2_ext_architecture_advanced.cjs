'use strict';
// Only the operator-selected external compiler is loaded. All repository inputs are text.
const fs = require('node:fs');
try {
  const ts = require(process.argv[2]);
  const data = JSON.parse(fs.readFileSync(0, 'utf8'));
  let options = null;
  if (data.config !== null) {
    const parsed = ts.parseConfigFileTextToJson('tsconfig.json', data.config);
    if (parsed.error || !parsed.config || typeof parsed.config !== 'object' || Array.isArray(parsed.config) ||
        'extends' in parsed.config || 'references' in parsed.config) throw Error('unsupported config');
    options = parsed.config.compilerOptions ?? {};
    if (typeof options !== 'object' || Array.isArray(options)) throw Error('invalid options');
    options = {base_dir: options.baseUrl ?? '.', aliases: options.paths ?? {}};
  }
  let total = 0;
  const results = data.inputs.map(({path, source}) => {
    const tree = ts.createSourceFile(path, source, ts.ScriptTarget.Latest, true);
    if (tree.parseDiagnostics.length) return {path, status:'parse_error', refs:[]};
    const refs = [];
    function literal(expr, depth=0) {
      if (!expr || depth > 32) return null;
      if (ts.isStringLiteralLike(expr)) return expr.text.length <= 4096 ? expr.text : null;
      if (ts.isParenthesizedExpression(expr)) return literal(expr.expression, depth+1);
      if (data.concat && ts.isBinaryExpression(expr) && expr.operatorToken.kind === ts.SyntaxKind.PlusToken) {
        const left = literal(expr.left, depth+1), right = literal(expr.right, depth+1);
        if (left !== null && right !== null && left.length + right.length <= 4096) return left+right;
      }
      return null;
    }
    function add(node, expr, kind) {
      if (++total > data.max_refs) throw Error('reference limit');
      refs.push({kind, line:tree.getLineAndCharacterOfPosition(node.getStart(tree)).line+1, ref:literal(expr)});
    }
    function visit(node) {
      if ((ts.isImportDeclaration(node) || ts.isExportDeclaration(node)) && node.moduleSpecifier) add(node,node.moduleSpecifier,'static');
      else if (ts.isImportEqualsDeclaration(node) && ts.isExternalModuleReference(node.moduleReference)) add(node,node.moduleReference.expression,'static');
      else if (ts.isImportTypeNode(node) && ts.isLiteralTypeNode(node.argument)) add(node,node.argument.literal,'type');
      else if (ts.isCallExpression(node)) {
        if (node.expression.kind === ts.SyntaxKind.ImportKeyword) add(node,node.arguments[0],'dynamic');
        else if (ts.isIdentifier(node.expression) && node.expression.text === 'require') add(node,node.arguments[0],'require');
      }
      ts.forEachChild(node, visit);
    }
    visit(tree);
    return {path,status:'parsed',refs};
  });
  process.stdout.write(JSON.stringify({options,results}));
} catch (_) { process.stderr.write('advanced parser failed\n'); process.exitCode=2; }
