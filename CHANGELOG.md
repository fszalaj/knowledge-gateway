# Changelog

All notable changes to knowledge-gateway. Consumers track the **PyPI** package
(`uvx --refresh --from knowledge-gateway`); each release auto-propagates on next launch (no
per-repo re-pin). Every release is also an immutable `vX.Y.Z` tag for pinning/audit.
Persistent installations update through their configured updater or an explicit reinstall.

## Unreleased

### Added
- Cross-file `calls` edges (INFERRED, `scope: cross_file`): calls through JS/TS named, default and
  namespace imports, JSX elements and Python `from x import f` / `import x as m` bindings now reach
  the definition in the imported file, following `export { a } from` and `export * from` barrels.
  A name resolves only through what the target file really exports (its export list, `export default`,
  `export { f as default }`, named and `*` re-exports; a name two `export *` sources provide differently
  is ambiguous, also through enclosing barrels, and gets no edge; a missing `default` is never guessed
  from the local name). Barrel chains resolve iteratively, so depth has no recursion limit. Bindings
  follow scope: Python resolves names through nested function, lambda and comprehension scopes (class
  bodies excluded), and an external import hides an outer first-party one; TS/JS sees parameters,
  arrow parameters, destructuring patterns, loop and catch bindings and block declarations, inherited
  by nested functions; `ns.f()` never means a local `f`, and lowercase JSX host elements are not calls.
  A call to a nested or module-level function is kept beside the `defines` edge of the same pair. Before, every graph held within-file calls only. `graph.calls_cross_file`
  reports the edges actually written; communities are still computed without them.
- TS/JS re-exports (`export ... from`) are import edges.

### Changed
- Python calls made inside methods and at module level are attributed to that method or module.

### Fixed
- Python imports are resolved the way CPython would load them for the importing file
  (`gateway/codegraph/pyimport.py`, rules in the README): `sys.path` edits apply with list semantics
  against a modelled standard library position, by scope and run order (a function first called from
  module code sees only the edits above that call), path tests such as `is_file()` are decided on the
  files on disk, already imported top-level names are reused with their submodules, a package beats a
  same-named module (also for relative imports), a name its `__init__.py` binds (and does not `del`)
  is not a submodule, namespace directories merge across search locations level by level with a
  regular package or module in any location winning, an import that may not run (under `if`, a loop
  or `except`) is not the first load, and an undecided `a if c else b` with an unknown arm is unknown.
  Imports whose search path depends on run-time order carry `dynamic_path: true`, whatever the
  target; any other change of `sys.path` (slicing, `extend`, `del`, aliases, `site.addsitedir`),
  a layout-dependent insert index or a rebound path name makes the file dynamic. Built-in and
  preloaded modules are never local files; functions called through other functions run at that
  call. Sources with a UTF-8
  byte order mark parse.
- Python: an `except E as f` name shadows other bindings of `f` inside its handler, and calls in
  annotations of a module with `from __future__ import annotations` are not edges.
- TS/JS: a function given as a parameter default (`f = () => 1`, also inside destructuring) is the
  local `f`; `var` in `for-in`/`for-of` binds in the function; a named function expression's name is
  visible only inside it; `export var` exports; an exported value that is not a function shadows
  `export *`; a function under an object property is not a local that `export { f }` can name. In a
  file the parser only recovers from, a call to a name unbound on its scope chain keeps the by-name
  match within the file.
- Barrel resolution follows the ES `ResolveExport` cycle rule: a name met again on the current path
  resolves to nothing for that path only, so mixed `export *` / `export { f } from` cycles give the
  same answer in every query order. Answers are computed once per key over strongly connected
  components (linear outside cycles); an exported value that is not a function (`export const f = 1`,
  `export * as f`) is ambiguous against a function of the same name through `export *`;
  `export default function f` does not export `f`; `export const g = function f() {}` exports `g`.
- TS/JS: `forwardRef`/`memo` components bind their variable; `f = () => ...` to a declared variable
  binds it; `Class.staticMethod()` reaches that class's own method; the damaged-tree
  fallback ignores reserved words.
- TS/JS: `this.f()` reaches only a method of the enclosing class and other member calls only class
  methods, never a top-level function of the same name; a variable written more than once names no
  function; exported values through export lists, aliases and `export default <value>` are values,
  ambiguous against a function under `export *`; a barrel cycle whose search budget runs out is
  unknown (no edge) instead of not found. Answers carry the export binding, so `export default f`
  and `export { f }` are two bindings (ambiguous together under `export *`); a re-export from a
  package and an `export *` from a package keep a name from resolving to a repository function;
  `export let f` written again, a destructuring write and a type-only export bind no function;
  `export default () => ...` is a def named `default`; `this` follows the nearest non-arrow
  function, static and instance methods are told apart; `(f)()` and `(a ?? b)()` keep the
  by-name match; member calls on objects the file cannot see (`JSON.parse()`, `this.x.f()`) give
  no edge. The cycle budget is per strongly connected component, so answers never depend on
  file or query order; barrel plans are expanded once per key (no quadratic `export *` fan-in).
- Python: a class body runs where it stands (its calls see the bindings above it) and only when
  its class statement surely runs; a `Path` object on `sys.path` keeps its list place; a
  namespace package reused after a path edit searches the current path; a package name bound only
  in some branches or by a loop gives both the attribute and the submodule edge, flagged; a bare
  annotation binds nothing; repeated `D = D` assignments are worked out once.
  Statements after `return` or `raise`, and in a `with` after its first statement, may not run; a
  generator's body runs at `next()`, not at the call; a walrus, `with ... as`, `match` capture or
  `except ... as` in a package's `__init__.py` binds (or may bind) its name; a regular package or
  module loaded earlier keeps its directory, so only a reused namespace package is flagged.
- Python: insert indexes other than 0 and 1, path edits inside expressions, entries of unknown type,
  names rebound by `match` or an import, possible first loads and modules reused after a later path
  edit make imports dynamic; `Path` entries are skipped; paths above the repository root resolve to
  nothing local; `zipimport`, `importlib` and frozen modules are never local; a binding takes effect
  after its value is evaluated; branch-only names in a package `__init__.py` are uncertain.
- Python: bindings follow source order within a scope, aliases `g = f` are followed, a nested function
  sees the module binding in force when module code first calls it, the first load of a module in a
  function that module code called earlier is the cached one, module-level `sys.path` edits run before
  a function's own, a global changed before the call is the one used, class bodies keep their names,
  an `except ... as f` name shadows inside lambdas and comprehensions of the handler too, local
  variable annotations are not calls, and `f: object` alone in `__init__.py` binds no attribute.
- `list_graphs` skips JSON in `.graph/` that is not a node-link graph (for example a manifest)
  instead of failing the whole listing.
- Cap `tree-sitter-language-pack` below 2.0 in the `graph`, `graph-all`, `all` and `dev` extras: the 2.0.0 release
  (2026-12) breaks the tree-sitter extraction tests, so installs that resolve fresh (`pip install -e .[dev]`) failed.

## v0.14.1 - 2026-11-06

### Fixed
- Prevent Git commands from reading the MCP input stream. Add an opt-in converter preload for Windows clients where
  native dependencies can stall when first loaded in a worker thread.

## v0.14.0 - 2026-11-06

### Added
- Team vault kit for vaults built from a clone of this repository: `repos.example.txt` and
  `team.example.txt` (templates for `repos.txt` and `team.txt`, with `# git-base:` and
  `# github-team:` lines), `scripts/sync-repos.sh` and `scripts/sync-repos.ps1` (clone and
  fast-forward the listed repositories into `repos/`, never forcing anything),
  `scripts/roster_check.py` (compare both files with the GitHub team through `gh`) and the
  `vault-roster` skill. The onboarding prompt asks whether the vault serves a team and uses them.

### Changed
- CI tests the latest stable Python 3 available to GitHub Actions. Installation guidance recommends the latest stable Python 3; the package still requires Python 3.11 or newer.
- The Claude Code plugin manifests (`.claude-plugin/plugin.json` and `marketplace.json`) are
  removed. Claude Code reads the skills the way `AGENTS.md` (imported by `CLAUDE.md`) instructs,
  from `.agents/skills/<name>/SKILL.md`, so there is no plugin to install or keep in step with
  the package version, and the `/knowledge-gateway:*` commands are gone. A root `.mcp.json` and
  other Claude Code project files are allowed again; the validator now treats `.claude-plugin/`
  as a retired path.

### Documentation
- The onboarding prompt now runs before anything is cloned: the agent asks where the vault should
  go (a new repository based on a knowledge-gateway clone, or an existing one) and which
  repositories to scan, then plans prerequisites, vault, MCP, source clones, wiki pages per
  repository, code graphs, verification and the pull request.
- Windows with Smart App Control: the README and the `gateway-setup` skill show how to run the
  gateway on the signed python.org Python as `python -m gateway` (and the graph builder as
  `python -m gateway.codegraph.cli`), because Smart App Control blocks uv's own Python builds and
  the `knowledge-gateway.exe` launcher it generates.
- The README has a diagram of shared server mode: token check, per-vault access list, path
  guards and attributed commits.
- The README is shorter and written for someone deciding to use the gateway and setting it up.
  The per-pass code graph reference moved to `docs/code-graph.md`, and distribution, server
  operation and the release procedure moved to `docs/operations.md`. The architecture and release
  diagrams stay in the README.
- New "Onboarding with an AI agent" prompt in the README: the agent plans the onboarding with you
  (prerequisites, vault, MCP configuration, source clones, code graphs, verification) and changes
  nothing until you approve.
- New `repos/` folder for local clones of the repositories a vault describes; its contents are
  git-ignored (only `repos/README.md` is tracked) and excluded from the sdist.
- `AGENTS.md` now forbids AI attribution and the em dash character; the em dashes in docs,
  comments and messages were replaced.

## v0.13.0 - 2026-11-05

### Breaking
- **The skill pack moved from `skills/<name>` to `.agents/skills/<name>` in the repository.**
  Update scripts, docs and links that copy from or point at `skills/...` in a clone or on GitHub
  (for example `cp -R knowledge-gateway/skills/wiki-query ...` or `tree/main/skills/...` URLs)
  to `.agents/skills/...`. Existing consumer copies are unaffected, and the sdist still ships
  the pack under `skills/`. Paths in `manifest.json` are now relative to the pack
  (`<name>/SKILL.md` instead of `skills/<name>/SKILL.md`), so they resolve in the repository,
  in the sdist and in copies alike.

### Added
- **The code graph reads infrastructure, CI and low-code repositories, not just code.** New
  dedicated repo-level passes, all stdlib + PyYAML so they also run under `[graph-slim]`:
  Azure Bicep (templates, `.bicepparam` files, modules, resources, Key Vault secret reads by
  name, and the deployment scripts that run them), Docker and compose (stages, base images,
  what is copied in and run, services, mounts, build and push scripts), Kubernetes and Helm
  (charts, dependencies, values files and overlays, the releases `helm upgrade` scripts
  install, plain manifests and kustomizations, and what resources reference), GitHub Actions
  (workflows, jobs, actions, reusable workflows, secret and variable names, and the scripts
  `run:` lines execute), Appsmith git-sync exports (pages, widgets, queries, datasources and
  the bindings between them), and dependency manifests (pyproject, requirements, package.json,
  .NET projects and solutions, Ansible Galaxy requirements). A pass that references a file
  another pass owns uses that pass's id, so the graphs join.
- The Ansible pass now finds playbooks anywhere in the tree, follows `import_playbook`, links
  `template` / `copy` tasks to their source files, and reads INI and YAML inventories and
  `group_vars` / `host_vars` (which group or host they configure, never their contents), so
  `targets` edges show which hosts a play runs against.
- Graph metadata gains `passes`: each dedicated pass that ran and how many nodes it emitted,
  so `graph_stats` shows whether a pass found nothing or was never reached.
- **CI, runtime and API passes.** Four more dedicated passes, also stdlib + PyYAML: Jenkins
  pipelines (declarative and scripted stages and their order, credential ids, and what steps
  run, build, push and deploy - Docker images, Helm releases, Elastic Beanstalk environments,
  .NET projects), AWS Elastic Beanstalk bundles (`.ebextensions` option and resource names,
  EB CLI and `aws-*-tools-defaults` targets, platform hooks, Procfile, Dockerrun), HTTP request
  files (`*.http` / `*.rest`: each request's method, route shape, header and variable names, and
  the files and requests it uses), and ASP.NET Core endpoints (attribute-routed controllers and
  minimal APIs as `endpoint:<METHOD> <route shape>`, with the handler file and the project that
  serves it). Their ids for files, projects, images, releases and environments are the owning
  pass's, so a Jenkins stage, the project it deploys and the Beanstalk environment it targets
  are one path.
- **Post-merge links**, reported as `links` in the graph metadata and the `graph_build` reply:
  joins that need every fragment run once after the merge. The first, `calls_api` (`INFERRED`,
  with a `match` tier), links an Appsmith query or an HTTP request to the ASP.NET endpoint whose
  method and route shape it matches. A link that raises is reported as `-1` and costs only its
  edges.
- Jenkins `dotnet test` steps link the stage to the project they test (`tests`), and an
  environment a Jenkins deploy names hangs off its `beanstalkapp:` node even when no Beanstalk
  file names it; both passes apply one set of application and environment name rules, so one
  deployment has one id. ASP.NET endpoints carry `optional_segments`, and `calls_api` also
  matches a client that leaves an optional trailing parameter out. When two passes emit the
  same node, its `source_file` and `source_location` now always come from the same pass.
- Appsmith query nodes carry `route_shape`, their path shape in the canonical form the HTTP and
  ASP.NET passes use, so the three meet on one string. `path` is unchanged.
- A Galaxy requirement `provides` (`INFERRED`) the role a playbook references by its name, or
  `ns.coll.<role>` for a collection, so an installed role is typed instead of dangling.
  `graph_build` replies with `passes` too.

### Security
- Every new pass copies names, never values: no environment or build-arg values, parameter
  defaults or assignments, Kubernetes Secret data, datasource URLs, credentials, headers or
  bodies, or inventory variables reach a graph. Each pass is tested with a planted value that
  must not appear anywhere in its output. An Appsmith query keeps only the shape of its URL
  path: a segment that is not a plain word becomes `{}`, so a token carried in the path never
  reaches the graph.
- The Jenkins, Elastic Beanstalk, HTTP and ASP.NET passes follow the same rule, each with its
  own planted-value test: no Jenkins environment, parameter or option value, credential secret
  or shell text; no `option_settings` value, command text or defaults-file value beyond the
  application, environment, solution stack, project path and a plain region code; no request-file variable, header or body value, host,
  userinfo or query string; no route constant, policy name or `appsettings` value. URL paths
  keep only the shared shape (plain word segments or `v<n>`, everything else `{}`); the query
  string and fragment are cut before any host logic, so nothing they hold (an embedded URL, a
  `/`) can turn into a path segment, and a request-file base variable contributes only one `{}`
  per segment of its path, never its text. A value-taking `helm` or `podman push` flag the
  Jenkins, Kubernetes and Docker passes did not know (`--kube-tls-server-name`, `--keyring`,
  `--tls-verify`, `--sign-passphrase-file`...) is no longer read as a release or image name.
- Hostile runtime-pass input stays linear: every Jenkins bracket search and filesystem lookup is
  charged to the file's work budget (lookups are also capped per file, as in the HTTP pass), a
  Beanstalk option map repeated through YAML aliases is read once, and an ASP.NET `MapGroup`
  prefix never grows past the route limit or nests past 32 groups - a chain of reassigned
  groups used to take memory quadratic in its length.
- A hostile or broken file costs that file, never the build or the server: the Ansible pass
  parses YAML with the pure-Python loader (libyaml crashed the process on deep nesting),
  recursive YAML aliases and deeply nested JSON are skipped, alias-amplified work and output are
  capped per file, regexes that were quadratic on unclosed delimiters are linear scans, COPY
  wildcards never follow directory links, and `build_graph` reports a pass that still raises
  as `-1` in `passes` instead of failing.

### Changed
- A repository built on this tree can add its own skills to `.agents/skills/`: the test suite now
  requires the bundled skills to be present instead of exactly that set, and added skills are
  validated like the bundled ones (registered in `manifest.json`, documented tools, frontmatter).
- When two passes (or one) relate the same pair of nodes in two ways - a Docker stage that
  copies a script and then runs it, a widget that runs a query and reads its data - the graph
  keeps one edge, as before, but now lists every relation in its `relations` attribute instead
  of silently keeping the last one. The primary `relation` is the first one written, unless a
  later one is `EXTRACTED` and the first was only `INFERRED`.
- `graph_neighbors` returns an edge's `relations` list when the pair carries more than one.
- Ansible task ids in a playbook carry the play index and section
  (`task:<rel>:<play>.<section>.<i>:<name>`): same-position, same-name tasks of different plays
  or sections were one node. Task ids in a role's task files are unchanged.
- `file:<rel>` nodes have one shape whichever pass writes them (label = basename, type `file`
  or `directory`, file_type `file`), so merge order no longer changes a node's attributes.
- The Ansible playbook rule is narrower: a root-level YAML list counts as a playbook only when
  its plays carry `hosts` or `import_playbook`. Vault-tagged (`!vault`) values parse to nothing
  instead of making the file unreadable.
- **Agent instructions and skills no longer depend on git symlinks.** On Windows without
  Developer Mode, and in any `core.symlinks=false` checkout, the four tracked symlinks checked
  out as 9-byte text files, so agents got no instructions and no skills. `CLAUDE.md` is now a
  regular file importing `@AGENTS.md`, and `GEMINI.md` imports `@./AGENTS.md`. The canonical skill
  pack is the real directory `.agents/skills/`, which Codex, Gemini CLI, GitHub Copilot and
  Cursor discover natively. The `.claude/skills` alias is gone: Claude Code loads the pack once
  you opt in to the repository plugin in `.claude-plugin/` (`claude --plugin-dir .` per
  session, recommended; or, with exactly one clone per OS user, a persistent
  `claude plugin marketplace add ./ --scope local` plus
  `claude plugin install knowledge-gateway@knowledge-gateway --scope local`, which registers the
  clone per OS user and copies its working tree into the plugin cache); skills appear as
  `/knowledge-gateway:<skill>`.
  The validator and tests now reject any tracked symlink, retired-layout entries, import lines
  hidden in code fences, plugin manifests Claude Code would refuse, and plugin default
  components at the repository root, and require the plugin version to match the package.
  An unreadable git index fails the no-symlink check in CI and prints a warning locally.
  Releases now bump `.claude-plugin/plugin.json` together with `pyproject.toml` and
  `server.json`.

### Documentation
- Focus setup documentation on Gateway interfaces, per-user authentication, and vault ACLs.

## v0.12.0 - 2026-09-08

### Breaking
- Retire the `stable` compatibility branch. Replace git `@stable` requirements with
  `uvx --refresh --from 'knowledge-gateway[graph]' knowledge-gateway --local`, preserving any
  existing extras and vault arguments. Persistent servers can use
  `uv tool install 'knowledge-gateway[graph,convert]'`; pin `==X.Y.Z` for a fixed version.
  Releases continue from green CI on `main` to PyPI and immutable tags.

### Added
- **A built graph says where it came from.** `graph_build` and `knowledge-gateway-graph` now
  write a `<name>.meta.yaml` sidecar - source revision, build time, builder version and the
  snapshot's SHA-256 - and `graph_stats` and `list_graphs` return it with every answer. A graph
  is a snapshot: it cannot refuse to be stale, and the reader had no way to tell a fresh one
  from a snapshot of a revision that no longer exists. `list_graphs` carries each snapshot's
  revision and build time; `graph_stats` adds `snapshot_matches`, false when the snapshot
  changed after its manifest was written, and reports a missing or unreadable manifest as such
  rather than omitting it, which would read as "no problem". The sidecar records the source directory's
  basename, never an absolute path, because these fields reach clients in shared mode.

### Changed
- Release completion checks PyPI and GitHub artifacts without a moving branch. GitHub receives
  verified PyPI bytes, incomplete tagged releases resume from their source tag, and conflicting
  published artifacts or a PyPI version without a source tag stop for investigation.
- Update the locked `tree-sitter-language-pack` dependency to 1.16.1.
- **Agent guidance: a session-harness reference and a `CLAUDE.md` alias.** `AGENTS.md` now points
  substantive work at the installed personal `session-harness` skill, records where this
  repository's durable context and handoffs live, and `CLAUDE.md` is a relative symlink to it, so
  Claude Code loads the same contract that Codex, Copilot and Cursor already read.
- **Skills: field-tested guidance folded back into `wiki-query`, `wiki-curate` and `wiki-lint`.**
  Verify possibly stale vault state against live evidence and the code graph, re-read a page right
  before patching it, keep `created`/`updated` semantics, fix only the failures a batch introduced,
  keep derived `.graph/` snapshots out of vault history, and report the deterministic gate apart
  from the manual checks.

- **Skill and deploy text caught up with the v0.9.0 extras swap.** `gateway-setup` and
  `code-graph-build` still described `[graph]` as the Python/Ansible profile and
  `[graph-all]` as the broad one; `[graph]` has been the broad profile since v0.9.0 and
  `[graph-slim]` is the narrow one. `code-graph-explore` gained the Fabric node ids and
  relations, `gateway-operations` now describes the updater and the automated release the
  repository actually has, and the deploy units name PyPI rather than `@stable`.
- **`code-graph-build` says how to compare a rebuild with the snapshot it replaces.** Node ids
  carry `#L<line>`, so one inserted line renumbers everything below it and a substring match on
  a name like `page` hits half a repository - two ways for a validation step to report a
  confident, wrong verdict about a rebuild.
- **`gateway.server.repo_layout` is a function.** The vault/repository layout detection was
  inline in `build_local_server`, where nothing could observe it: `git -C <vault>` reaches the
  same repository either way, so its tests could only assert that a server object exists.
- **Dead code removed**, as reported by the audit: `graph.graph_dir`, the unused `context`
  parameter of the ripgrep wrapper (a no-op even when passed), and the async branch of the
  error-mapping decorator, which no tool used - a test now fails if a tool ever becomes async.
  The uninstalled-source version fallback says `0+unknown` instead of the long-deleted `0.2.0`.

### Fixed
- **`patch_note` could destroy a note's frontmatter.** A note whose closing `---` sits at
  EOF has no trailing newline, so the inserted block was glued onto the fence
  (`---## New`), and the frontmatter stopped being frontmatter. The fence terminator is
  now normalised once, where the block is split off.
- **A frontmatter value YAML cannot construct no longer breaks a query.** ruamel raises
  `ValueError`, not `YAMLError`, for a well-formed scalar it cannot build - an out-of-range
  date such as `updated: 2026-13-45`. `read_frontmatter` promised to be lenient about a bad
  note and was not, so one such note failed `query_notes` with a masked error and
  `patch_frontmatter` with an unprefixed one.
- **One unreadable note no longer fails a whole query.** `query_notes` read every listed
  note directly: a non-UTF-8 note aborted the query with a masked error, and a symlinked
  note pointing outside the vault was read even though `read_note` refuses it. It now
  goes through the same `safe_note_path` guard and skips what it cannot read.
- **`search`, `backlinks` and `list_tags` no longer fail on a non-UTF-8 note.** ripgrep
  reports such a line as base64 `bytes` rather than `text`; the wrapper read only `text`
  and raised `KeyError`. A match whose *filename* is not valid UTF-8 is dropped instead of
  reported under a lossy name that could belong to a different note.
- **`list_tags` counted at most 1000 lines.** The aggregate inherited the ceiling meant
  for a client-facing search, so it silently undercounted tags - and dropped rare ones -
  in any vault with more tagged lines than that. The ceiling is now 50000 lines, above any
  real vault; it bounds memory rather than promising an exact count.
- **`rename_note` derives its stems from the validated paths.** A trailing slash in
  `old_path` yielded an empty stem, which rewrote every `[[#heading]]` and `[[|alias]]`
  link in the vault; on a case-insensitive filesystem a case-mismatched `old_path` also
  re-created the note under its old name (`samefile` now decides, not string equality), and one unreadable note no longer aborts the whole rename.
- **`read_canvas` rejects a canvas that is not a JSON object**, instead of returning a
  list or scalar from a tool declared `-> dict`.
- **`convert_to_markdown` has an allowlist.** It accepted any non-hidden file in a vault,
  which contradicts the note surface being `.md`-only precisely so a token cannot reach a
  config or secret file that happens to live in the vault. It now takes the document
  types it advertises (`CONVERT_EXTS`) and refuses the rest with `not_convertible:`.
- **A slow git command no longer bricks a repository.** The 30s guard killed git with
  SIGKILL, which leaves `.git/index.lock` behind and fails every later commit until a
  human removes it. git is now asked to stop first, and only killed if it will not.
- **One unreadable file no longer aborts a whole graph build.** The Python pass caught
  only `SyntaxError`, so a broken symlink, an unreadable file or a NUL byte in the source
  killed the build; the Ansible filter-plugin pass and the Fabric model reader had the
  same hole.
- **`--languages` rejects a name it cannot use.** The builder takes tree-sitter language
  names (`javascript`), but the CLI's own example showed extensions (`js ts`), and an
  unknown name silently dropped every file of that language instead of failing. The check
  lives in the builder, so `graph_build` cannot replace a good graph with an empty one
  either.
- **src-layout repositories resolve their own imports.** `src/pkg/mod.py` is imported as
  `pkg.mod`, which was indexed only as `src.pkg.mod`, so every first-party import in such
  a repository became a phantom `extmodule:` node - exactly what the resolver exists to
  prevent. That is the only inferred spelling: an exact path always wins over it, and no
  prefix is guessed from any directory that merely holds an `__init__.py`.
- **`graph_neighbors` is deterministic.** It truncated an unordered set, so the returned
  subset varied per process and could drop the centre node itself; edges reached from both
  ends at depth >= 2 were also returned twice. Nodes now come centre-first in discovery
  order, edges are unique, and a result that dropped
  nodes or edges says so.
- **`graph_neighbors(direction=...)` is validated.** An unsupported value silently returned
  the centre node alone; the parameter is now an enum in the tool schema.
- **`read_attachment` reports the file's real media type.** Everything that is not an image
  arrived as `application/<extension>` - a `.mp3` as `application/mp3` - and its resource URI
  repeated the extension (`song.mp3.mp3`). The type is now derived from the filename; the
  resource URI is the bare filename, as it was before - it never carried a server path.
- **`rename_note` counts a symlinked note once.** A vault-internal symlink resolves to the
  note it points at, so that note was rewritten twice and counted twice, reporting more link
  rewrites than actually happened.
- **Ansible tasks inside `block` / `rescue` / `always` are their own nodes.** Nested task lists
  restart at index 0, so a block's first task and the file's first task shared an id whenever
  they shared a name, and two tasks collapsed into one. `include_tasks` targets are normalised
  too, so a `../` include reaches the real file node instead of a dangling one.
- **The daily updater no longer strips a server's extras.** `deploy/auto-update.sh`
  reinstalled `knowledge-gateway==<version>` without `[graph,convert]`, so the first
  automatic update took the graph and conversion tools off a server that was installed
  the way the README prescribes.
- **`server.json` was two releases behind** (0.9.0 against a 0.11.0 package), pointing MCP
  Registry clients at a version without the Fabric pass. A test now fails when the
  manifest and the package disagree, since the bump is a manual release step.

## v0.11.0 - 2026-08-19

### Fixed
- **Fabric: the activities inside control-flow branches were invisible.** Only `ForEach` and
  `Until` put their children under a plain `activities` list; `IfCondition` writes
  `ifTrueActivities` / `ifFalseActivities` and `Switch` writes `defaultActivities`. Everything in
  those branches was missing - no node, no `contains` edge, none of its own references. The second
  half was worse than the omission: the reference walker skipped only the one key it knew, so a
  loop or a condition was credited with the reference of the child it was hiding, and the graph
  claimed the container invoked the pipeline. That is a different statement about when the work
  runs, and it looks correct until you open the JSON. Both follow from one table of branch keys,
  now shared by the activity walker and the reference walker. On a real git-integrated workspace
  this recovered 16% of the activities and moved five `invokes` edges onto the activity that
  actually makes the call.

### Added
- **Fabric: the whole `ItemType` list.** The extractor knew 16 of the 51 item types the Fabric
  REST API defines, so a workspace using any of the other 35 silently reported fewer artifacts
  than it has. The list is now the full enum, kept alphabetical so it can be diffed against the
  source it came from.
- **Fabric: v1 system files are read.** `item.metadata.json` and `item.config.json` are accepted
  alongside `.platform`, so a repository written before the format changed gets its recorded
  display name and logical id instead of a guess from the folder stem - which is also what makes
  its id-based references resolve.

### Changed
- **A Fabric artifact now needs a system file, not just a folder suffix.** Several item types are
  ordinary words - `Map`, `Plan`, `Ontology`, `Report` - so with the full type list a suffix match
  alone would claim a `world.Map` in a game repository or a `rollout.Plan` in any repository at
  all. Every real item directory carries `.platform` or the v1 pair, so that file is the evidence.

## v0.10.0 - 2026-08-19

### Added
- **Microsoft Fabric extractor.** A git-integrated Fabric workspace is mostly JSON and TMDL, and
  the graph saw none of it; adding JSON as a language would have emitted a node per key and
  answered nothing. The new repo-level pass reads `.platform` descriptors for artifact identity,
  `pipeline-content.json` for activities and their order, TMDL for tables and measures, and the
  report's dataset reference - then links each artifact to the `module:` node the Python pass
  already produced for its notebook code, which is what joins the artifact map to the code graph.
  References resolve by logical id or display name, because real exports use both.

### Fixed
- **PowerShell functions and SQL DDL are extracted.** Both languages parsed already, yet a `.ps1`
  or `.sql` file produced a bare `module:` node with nothing under it - indistinguishable, from
  the outside, from "this tool only handles Python and Ansible". PowerShell names functions in a
  dedicated node the name resolver did not know, and SQL's `create_table` / `create_view` /
  `create_procedure` kinds were missing from the definition table.

## v0.9.0 - 2026-08-18

### Changed
- `[graph]` now installs the tree-sitter parser pack, so the code graph covers all ~30 supported
  languages by default. Asking for a code graph and getting one that cannot read your language
  was the wrong default. `[graph-slim]` is the old Python-and-Ansible-only profile;
  `[graph-all]` stays as an alias of `[graph]` so existing pins keep resolving.
- README corrected: the code graph is no longer described as an optional add-on or as an
  "Ansible" graph, the release procedure matches the automation (a version bump on `main` is the
  whole release), the server update job keys on the published version rather than on `stable`
  moving, and a new **Branches** table states what `main`, `stable` and `vX.Y.Z` each mean -
  including that `stable` currently equals the latest release and exists so it can lag `main`
  later without any consumer changing a pin.
- Package summary no longer calls the code graph optional; it is a first-class capability of the
  recommended install.

## v0.8.9 - 2026-08-18

### Changed
- `stable` is back and stays: PyPI is the recommended channel, and the branch remains a
  permanent git alias for the latest release, moved by `release.yml` on every release. It was
  briefly deleted in 0.8.8 on the assumption that PyPI made it redundant; that assumption
  ignored anyone outside this account who had already pinned `@stable` from the old README.

## v0.8.8 - 2026-08-18

### Changed
- Distribution moved onto PyPI: consumers and servers resolve `knowledge-gateway` from the
  published package rather than from a git ref - README, `docs/agent-skills.md` and the
  setup/operations skills updated accordingly. (The `stable` branch was deleted here and
  restored as a permanent alias in v0.8.9.)
- The Mac auto-updater compares the installed version against the latest PyPI release instead
  of caching the `stable` SHA, so a half-finished update heals on the next run.

## v0.8.7 - 2026-08-18

### Fixed
- `release.yml` now anchors `stable` to the released tag rather than to `main`. The v0.8.6
  run moved `stable` two commits past its own tag, because the "already released" check
  compared `stable` against `HEAD` instead of against the tag. A half-finished release is
  still healed on the next green `ci`, but by finishing that tag's release rather than by
  dragging `stable` forward.
- The automerge workflow declares `checks: read` and `statuses: read`. Naming any permission
  scope sets every unnamed one to none, so the verdict queries returned 403.

## v0.8.6 - 2026-08-17

### Changed
- `release.yml` now cuts a release by itself: a green `ci` run on `main` whose `pyproject.toml`
  version has no tag yet tags the commit, publishes the GitHub Release and PyPI artifact, and
  moves `stable`. Pushing a `vX.Y.Z` tag by hand still works. Previously the tag, the release
  and the `stable` pointer were three separate manual steps, so `stable` could lag `main`.
- Dependabot pull requests merge themselves once every check on their head commit is green
  (`dependabot-automerge.yml`), so no `dependabot/*` branch outlives its checks.

The published package is unchanged from v0.8.5; this release is release plumbing only.

## v0.8.5 - 2026-08-17

### Fixed
- PyPI publishing now uses `pypa/gh-action-pypi-publish` v1.14.2, which accepts the Core
  Metadata 2.5 emitted by current builds.

## v0.8.4 - 2026-08-17

### Added
- Fourteen reusable, provider-neutral agent skills for gateway setup and operations, code-graph
  build/exploration and impact analysis, document conversion, durable wiki workflows,
  Obsidian-native authoring, and Cordis composability review.
- A machine-readable skill manifest, dependency-free validator, and CI tests that verify
  frontmatter, naming, inventory coverage, and documented use of the public MCP tool surface.
- Repository-wide `AGENTS.md`, GitHub Copilot instructions, a canonical top-level `skills/`
  directory, `.agents/skills` and `.claude/skills` discovery symlinks, sourced portable copying
  instructions, and an end-to-end workflow documented in `docs/agent-skills.md`.

### Fixed
- Code-graph builds now prune hidden directories and common build or vendored output before
  extraction, while explicit `exclude` and `include` directory-name overrides cover generated
  trees and intentional first-party code in otherwise pruned locations.
- The graph extras keep `tree-sitter` below `0.26`, which segfaults on large TypeScript
  repositories.
- The `[convert]` extra now installs MarkItDown's PDF and Office format dependencies instead of
  failing at runtime with missing optional converters.
- `server.json` version metadata now matches the current `0.8.4` package version.

### Changed
- Hidden directories, including `.github`, are excluded from graphs by default and can be
  restored explicitly with `include`; the public `PRUNE` set now lists only non-hidden
  build and vendor directory names because `skip_dir` handles hidden names uniformly.
- `[convert]` and `[all]` now resolve the larger format-specific parser stack required for PDF and
  Office conversion; core and graph-only installs remain unchanged.

### Docs
- README now documents the bundled skills, recommended engineering loop, portability across
  agent clients, required extras, validation commands, and preserved security boundaries.

## v0.8.3 - 2026-06-27

### Fixed
- **Code-graph now resolves first-party imports to `module:<rel>` file nodes** instead of
  collapsing every import onto a phantom `extmodule:<name>` node. Previously `god_nodes` degree
  tracked file size (not fan-in) and `graph_shortest_path` between first-party modules routed
  through shared phantom nodes (noise). Now:
  - Python: dotted absolute (`pkg.mod`), relative (`from . / .. import`), and from-import
    submodules resolve, honoring the graphed-root package anchor (`root.name`).
  - TS/JS: relative (`./` `../`), `tsconfig.json` `paths`/`baseUrl` aliases (e.g. `@/*` -> `./src/*`),
    and extensionless / `.js`->`.ts(x)` / `index` resolution.
  Unresolved specifiers still fall back to `extmodule` (external/third-party). Measured on real
  repos, first-party import resolution went 0% -> 42-67%, and phantom hubs (`extmodule:backend`,
  `extmodule:@/lib/db`) became the real shared modules (`database.py`, `lib/auth/index.ts`, ...).
- The tsconfig reader is string-aware (a char scanner, not a regex), so `//` and `/*` inside
  string values like `"@/*"`, `"./src/*"`, `"**/*.ts"` no longer corrupt parsing of `paths`.

### Added
- `gateway/codegraph/resolve.py` (`ImportResolver`) and `tests/test_codegraph_resolve.py`.

## v0.8.2 - 2026-06-27

### Docs
- README architecture diagram lists each client separately (Claude Code, Codex, Gemini,
  Copilot / VS Code, Cursor, Antigravity) instead of grouping Cursor/Antigravity and omitting VS Code.

## v0.8.1 - 2026-06-27

### Added
- **Ansible role detection is now structural** - a directory with `tasks/*.yml` or `meta/main.yml`
  is a role. This maps a bare role (the repo root *is* a role), a collection of roles at the repo
  root (`<root>/<role>/...`), and the standard `roles/<x>/` layout - not only `roles/<x>/`. Roles
  stay keyed by bare name so `uses_role`/`include_role`/`role_depends_on` edges connect.

## v0.8.0 - 2026-06-27

### Added
- **Broad multi-language code graph (the `[graph-all]` tree-sitter pass) now works** across ~30
  languages: JS/TS/TSX, Go, Rust, Java, C#, C/C++, Ruby, PHP, bash, PowerShell, Terraform/HCL,
  Lua, Kotlin, Swift, Scala, R, Perl, Elixir, Clojure, Dart, SQL, Groovy, Julia, Solidity,
  Haskell, OCaml. Each file yields definitions (functions / methods / classes / structs /
  interfaces / traits / enums / types / namespaces + HCL resources), `defines` containment,
  `imports` edges (`extmodule:<name>`, capturing framework/library use), and within-file `calls`.

### Fixed
- The tree-sitter pass was **silently broken**: it was written for upstream py-tree-sitter
  (`parse(bytes)`, `node.type`, `node.children`) but the bundled binding exposes methods and a
  str-only `parse()`, so every file threw and the error was swallowed -> zero nodes. The extractor
  now uses portable accessors that handle both bindings, drops anonymous-arrow params being mistaken
  for defs, and bounds traversal. Added `tests/test_treesitter.py` + `tree-sitter-language-pack` in
  the `dev` extra so CI exercises the broad pass.

## v0.7.5 - 2026-06-27

### Distribution
- Published to PyPI as `knowledge-gateway` (Trusted Publishing), alongside the moving `@stable` git branch.

### CI
- Bumped `actions/checkout` to v7.0.0; refreshed the dev lockfile (pytest).

## v0.6.0 - 2026-06-27

### Added
- **Code graph (optional `[graph]` / `[graph-all]`)**: a `gateway/codegraph/` package builds a
  NetworkX graph of a source tree - Python (`ast`), Ansible (PyYAML walker: roles/tasks/handlers/
  `include_role`/`import_tasks`/`notify` + `task -> filter plugin` edges), and an optional broad
  tree-sitter pass (JS/TS/Go/Rust/Terraform/bash/PowerShell/...). New read-only MCP tools
  `list_graphs`, `graph_query`, `graph_neighbors`, `god_nodes`, `graph_shortest_path`,
  `graph_stats`; a local-only `graph_build`; and a `knowledge-gateway-graph` CLI.
- **Document conversion (optional `[convert]`)**: `convert_to_markdown` turns a vault file
  (PDF/Office/image/HTML/...) into Markdown via markitdown.

### Security
- Graph files live in the vault's `.graph/` and are vault-contained (resolved + `is_relative_to`
  the vault, so a symlinked `.graph` cannot escape). Malformed graphs map to `graph_invalid:`.
  Optional deps (networkx, tree-sitter-language-pack, markitdown) are imported lazily, so the core
  gateway requires none of them.

## v0.5.1 - 2026-06-16

### Changed
- **Server instructions**: point agents at `_templates/<type>.md` before creating a page
  (the folder is already reachable via `list_notes`/`read_note` - no new tools).

### Distribution
- **PyPI Trusted Publishing**: `release.yml` publishes to PyPI on a `vX.Y.Z` tag via OIDC
  (no token). First PyPI release - consumers can `uvx knowledge-gateway` (alongside `@stable`).
- **MCP Registry**: `server.json` manifest + a `mcp-name` marker in the README, for listing
  in the official MCP Registry.

## v0.5.0 - 2026-06-15

### Features (MCP-FEAT)
- **Attachments**: `list_attachments` + `read_attachment` - read binary vault files (images
  return as an inline `Image`; PDF/audio/video as a `File`), path-guarded, 25 MiB cap.
- **Obsidian Canvas**: `list_canvases` + `read_canvas` + `write_canvas` - read/write `.canvas`
  JSON (nodes including `group` nodes, edges, `color` fields), so agents can work with groups
  and colors.

## v0.4.2 - 2026-06-15

### Concurrency (CONC-1)
- **Per-repo write lock** (`fcntl.flock`): serializes read-modify-write tools
  (`patch_note` / `patch_frontmatter`) and concurrent commits across threads and processes on
  one host, fixing lost-update and mixed-commit races on the shared server. Taken once at the
  tool boundary (the inner commit never re-locks); degrades to a no-op (one-time warning) where
  fcntl/flock is unavailable, rather than failing the write.
- **Path-scoped commits**: each mutating op commits only its own files (`commit(paths=...)`),
  so a `commit=True` op cannot sweep and mis-attribute a concurrent op's pending change.
  `GIT_LITERAL_PATHSPECS=1` on every git call.

## v0.4.1 - 2026-06-15

### Docs
- README rewritten (enterprise style; architecture + `stable`-distribution mermaid diagrams; documents the `stable` "update once" model; AI-setup prompt fixed to `@stable` + `--local`).

### Changed
- The FastMCP server ships an `instructions` prompt describing the tools + Obsidian/git conventions to connecting agents.
- Reference deploy artifacts for the `@stable` model: `deploy/knowledge-gateway.service` (uv-tool binary) + `deploy/knowledge-gateway-update.{service,timer}` + `deploy/auto-update.sh`.

### Dependencies
- `ruamel.yaml` allowed up to `<0.20` (lock 0.19.1; Dependabot).

## v0.4.0 - 2026-06-15

### Security
- Server-mode **error masking**: the HTTP server runs `mask_error_details=True`; the
  gateway's expected client-facing failures surface as `ToolError`, while unexpected OS/git
  errors are hidden from the client.

### Features
- **`--local` vault auto-detect**: `--local` / `KNOWLEDGE_GATEWAY_LOCAL` auto-detects the
  cwd's vault (cwd-is-vault, `./wiki`, a real `*-obsidian-vault`, a child with `.obsidian/`),
  so one global codex/antigravity MCP config works in any repo. Explicit `--vault` still
  wins; a bare invocation still runs the HTTP server.

### Distribution
- Introduced the moving **`stable`** branch for "update once" rollout (see the header).

## v0.3.0 - 2026-06-15

Security, supply-chain, Obsidian-correctness and test coverage. Re-baselines the project
after the old `v0.2.0` tag was removed; pin this release's commit SHA (or a future PyPI
`==0.3.0`).

### Security & supply chain
- Runtime deps bounded to the current major (`fastmcp>=3,<4`, `pyyaml>=6,<7`, `ruamel.yaml>=0.18,<0.19`); `uv.lock` committed and CI-verified (`uv lock --check`).
- `tokens.yaml` is refused at load time if it is group/world-readable.
- `atomic_write` preserves an existing note's file mode (a new note is 0644, not mkstemp's 0600).
- systemd unit hardened with seccomp/capability/rlimit sandboxing (safe for a `--user` unit).
- CI: Node 24 SHA-pinned actions, Python 3.11-3.13 matrix, ripgrep installed, coverage; Dependabot for github-actions + uv.

### Features & correctness
- `backlinks` and `rename_note` match the flat note name **case-insensitively** (Obsidian resolves links that way) and accept a trailing `.md` and `^block`.
- `read_note` rejects a note over 10 MiB; `query_notes` handles a scalar frontmatter `tags:`.
- `__version__` is sourced from package metadata.

### Tests
- Coverage 54% -> 82%; added end-to-end tool tests plus rename / gitops / search / security suites.

### Planned
- PyPI Trusted Publishing, so consumers can `uvx knowledge-gateway==<version>` without a git fetch.
- Server-mode concurrency hardening (per-note locks, path-scoped commits) and error masking.

## v0.2.0 - removed

Initial release: local stdio + HTTP server, 14 git/Obsidian-aware tools, per-vault ACL,
path guards. This tag was deleted; use v0.3.0 or later.
