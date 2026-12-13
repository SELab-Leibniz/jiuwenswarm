# Hosted dependency capture：多 npm 根与未入库 lock 的设计（#93）

状态：调查与设计（rev 11：阶段 0、1 已实现，本版补实现反馈，待复审）。**gpt-6.3-astra 第 10 轮复审结论：Approve with changes，阻塞项 0；
阶段 0、1 可以按本版进入实施，剩余 8 个非阻塞项在实施评审中处理（`lh-review/codex-review-rev10-astra63.md`）。**基线：`research/lh-dependency-layouts` @ `2e47cb5f6`。
对应 issue：SELab-Leibniz/long-horizon-controller#93。本设计是 #93 的**部分修复**：阶段 1 的 4 题、阶段 2 的 4 题为目标，
它们都要先通过完整资格检查和真实镜像验证才算「接住」；另 2 题需单独开关评审，2 题继续路由并单独跟踪。

## rev 12：对齐 verifier 模式（`--dependency-parity verifier`，待复审）

**目标。** DeepSWE 的 verifier 在任务镜像里原地安装的依赖之上应用候选交付的补丁（按 `git status` 收集所有未被忽略的文件），再运行隐藏测试。
LH 的公开检查要预测的正是这个结果，所以交接给检查的依赖只需满足三点：与镜像中的依赖逐字节相同、位置相同、在检查之间不被改动。
依赖树是否与 lock 一致、候选自己提交的 `node_modules` 是否改变解析，都不影响这个预测：verifier 使用同一棵树，也会看到同样的候选文件。
这一模式在托管评测中成立（任务镜像与 verifier 镜像的依赖集合一致）；在开发者本机上不一定成立，因此做成显式开关，默认仍是 rev 11 的
lock 校验（`tracked-lock`）。

R1. **开关。** `--dependency-parity verifier` 只在 hosted suite 下生效（与捕获本身的生效条件相同），默认 `lock` 行为不变。捕获记录与
    manifest 的 `basis` 为 `image-tree`，布局标签为 `image-tree`；`lh.finished.dependency_capture` 的 `basis` 报告实际的 basis。
R2. **捕获条件。** 不看布局与 lock（单根、多根、workspace、pnpm、npm、yarn、lock 入库与否、多个独立根都可以），只要求每个外层
    `node_modules`：是真实目录且其上各级都是真实目录、其下没有入库文件、复制会放置的每个文件和链接都按入库 `.gitignore` 规则被忽略且规则
    来源入库（P6，批量 check-ignore）。目录（包括根本身）不必被忽略：`git status` 从不列出目录本身，只列出其中未被忽略的文件，delivered 补丁
    因此只会带上未被忽略的文件和链接。eicrud 的 `/node_modules` 与 `**/node_modules/**` 正是这种情形：`cli/node_modules` 这个路径本身不被
    命中，而其下的一切都被命中，verifier 看到的与「根被忽略」相同。只忽略了一部分文件时照旧拒绝（`entry_not_ignored`）。交接侧同样不在复制前
    询问根本身，复制后按同一规则（只看文件和链接）复查。其余照旧：移出工作区、逐文件 sha256 写入 manifest、只读封存；manifest 不记录 lock 标识、
    预期条目和依赖边。
R3. **链接。** 根内的相对链接照原样，须真实解析在工作区之内。指向工作区内的绝对链接（如 eicrud 的
    `cli/node_modules/@eicrud/shared -> /app/shared`）在 manifest 中记录原目标（`original_target`），并改写为指向同一位置的相对链接：
    在检出中它到达检出自己的（已打补丁的）源码，与 verifier 中到达打过补丁的工作区一致。改写后的链接同样须真实解析在工作区之内
    （否则 `link_escapes`），交接与复原时再按「不越出检出」核对。指向工作区外的绝对链接保持原样，标记 `outside`，记警告
    `absolute_link_outside_workspace`：verifier 读取的是同一个不受补丁影响的路径。只有 `image-tree` 的 manifest 可以带 `outside` 链接。
    捕获在 arena 上进行，而 arena 是调用方工作区（如 `/app`）的拷贝，镜像里的绝对链接写的仍是调用方的路径；因此捕获同时接收 arena 的来源
    `image_root`，目标落在 `image_root` 内的绝对链接按 arena 内对应位置改写（同样记录 `original_target`，同样须真实解析在工作区内）。
    arena 不复制的部分（任一级为 `.git` 或 `.pact`）按 `outside` 保留原样并记警告：delivered 补丁按 `git status` 收集，从不包含 `.git`，
    `.pact` 是控制器自己的状态，verifier 读到的与原路径相同，保留原链接与之一致；拒绝则会让整个捕获失败而得不到任何好处。
R4. **不适用的规则。** P1、P3、bin 规范化、夹具与遮蔽等 lock 一致性规则；P4 的候选标识核对（候选改动 manifest 或 lock 时 verifier 仍使用
    镜像的树）；P5 中「候选初始根位于捕获查找路径上即拒绝交接」及其命令查找建模（40 跳上限、两种读法）；规则 A 的资格证明。
R5. **保留的保证。** C1（manifest 摘要绑定、交接状态表、失败时拒绝整个检查集合）、guard 在检查之间的复原（包括改写的链接与 `outside`
    链接）、P6（捕获侧与验证交接后按候选规则复查）、writer 副本的删除与 G1，以及外层根在检查之间的复原与验收资格。
R6. **预检路由。** 该模式下能捕获即 `supported`（布局 `image-tree`），不路由；只有确实拿不到时（根不是真实目录、根下有入库文件、有文件或
    链接未被忽略或规则来源不合法、链接越界、读取失败或超出上限）按原决策表处理。该模式不询问根本身，因此不会出现 `root_not_ignored`：未被忽略
    的文件记 `entry_not_ignored`，不路由，保持 LH。
R7. **验证。** 用例 `tests/lh/test_dependency_parity.py`：meriyah（lock 未入库）、katex（yarn.lock 与 npm 安装的树）、delegation（两个独立根）
    的捕获与交接；eicrud 形态的改写链接在验证检出与 writer 中都到达检出自己的（打过补丁的）源码；工作区外的绝对链接保持原样并有警告；候选
    提交自己的 `node_modules` 时照常交接；检查改动改写链接或 `outside` 链接后在下一条检查前复原；反例：只有根本身未被忽略、整棵树未被忽略、
    根下有入库文件、根是链接、相对链接越界、改写后越界；正例另有只忽略根下内容（`node_modules/**`）、只忽略文件而不忽略目录、eicrud 的
    `**/node_modules/**` 加 arena 拷贝。默认 basis 不变（`test_the_lock_basis_stays_the_default`）。run_json 把调用方工作区作为
    `image_root` 交给 arena 的捕获（`test_the_hosted_arena_is_captured_knowing_the_caller_s_workspace`）。变异脚本
    `lh-review/probes/mutations-deps93-parity.sh`（14 个变异，锚点缺失即中止）。

## rev 11 相对 rev 10 的变化：实现反馈（第 11 轮复审后修订，待复审）

第 11 轮复审（`lh-review/codex-review-rev11-astra63.md`）裁定第 1 项可以接受，其余放宽或者证明不充分，或者实现放宽过宽；另指出 4 处
阶段 0/1 实现未落实的安全条件。下面 1–8 已按复审修订（每项末尾的「第 11 轮修订」），9–12 为新增条目。每条修订都先写出复现复审反例的
测试（在修订前的代码上失败），再改代码，并在变异脚本中有独立变异项。

阶段 0、1 实现后（`eb83cb9b`），在 14 题的真实 DeepSWE 镜像里对 `/app` 副本跑捕获与预检（探针 `lh-review/probes/p93c.py`、
`p93d.py`、`p93e.py`）：kea、koota（旧 pnpm）`ready`，katex、sql-formatter 按 `foreign_lock` 路由，testem ×2 按
`npm_untracked_lock` 路由，与设计一致；其余题暴露了 8 处与真实树不符的判据。本版只改这 8 处语义，逐条说明为什么不削弱
评审已确认的安全目标。每处都有正反例测试（`tests/lh/test_dependency_preflight.py`、`test_dependency_layouts.py`、
`test_dependency_handoff_phase1.py`），变异脚本 `mutations-deps93-phase1.sh` 增加对应变异。

**A. 预检一致性（§4.2 前提 4）。** 下面两处是回归：这几题在 `2e47cb5f6` 会路由，阶段 0 后判 `worktree_diverges` 不路由，
会在 LH 下无依赖地运行。

1. **换行属性（meriyah、ink-grid）。** 仓库入库 `* text=auto eol=lf`（极常见），rev 10 把 `text`/`eol` 一律视为转换属性。
   改为：`filter`、`ident`、`working-tree-encoding` 照旧判不一致；只涉及 `text`、`eol`、`crlf` 的文件，若磁盘字节中**没有 CR**
   则一致，含 CR 仍不一致。理由：`core.autocrlf` 已限定为未设置或 `false`、`core.eol` 不能设置，此时入库侧（clean）对这三个属性
   唯一的作用是把 CRLF 规范成 LF；没有 CR 的字节入库后就是原字节，`--no-filters` 的原始比较仍然成立，S0 中的 blob 与预检读到的
   HEAD blob 相同。两种大小写语义下属性必须相同的要求不变。
2. **`info/exclude` 与用户级 excludes（delegation）。** 镜像向 `info/exclude` 写入了 `backend/bun.lock`、`frontend/bun.lock`。
   rev 10 只要这些文件有有效规则就判不一致；改为直接计算「S0 会多收录的文件」：
   `git -c core.excludesFile=/dev/null ls-files -z --others --exclude-per-directory=.gitignore`（只用入库的 per-directory 规则，
   即 S0 的 `git add -A` 视角；不计用户级 excludes 只会让集合更大）减去 `git ls-files -z --others --exclude-standard`（调用方视角）。
   差集中每个文件都不在依赖根下、且文件名不是 manifest、npm/pnpm lock、`pnpm-workspace.*`、`.gitignore`、`.gitattributes` 时一致。
   其他包管理器的 lock（`yarn.lock`、`bun.lock`、`bun.lockb`）允许：它们只会让 S0 上的捕获走「有其他 lock」的拒绝分支，
   永远不能让结论变成 `ready`。因此 `core.excludesFile` 不再列入禁止的配置，用户级与仓库的 **attributes** 文件仍禁止。
   未入库的 identity 文件与依赖根下的文件仍必须被忽略；rev 10 第 9 轮复审要求的「规则来源合法」改由差集表达：只靠非入库来源才被忽略
   的相关文件必然出现在差集中并判不一致（`lock-only-in-info-exclude`、`tools/package.json` 只被 `info/exclude` 或用户级 ignore 忽略、
   依赖根只被 `info/exclude` 忽略，都仍判 `worktree_diverges`）。
   **第 11 轮修订（复审阻塞 1）：** 差集只证明了 S0 不会**多收**文件，没有证明 S0 不会**少收**已跟踪文件。反例：用户级 ignore 忽略
   `.gitignore`，调用方本地 `core.excludesFile=/dev/null` 把它覆盖掉；新仓库没有这条本地配置，`git add -A` 会漏掉 `.gitignore`，
   强制加入集合也补不回来。补充的证明：取新仓库实际继承的 excludes 文件（只看 system、global 作用域的 `core.excludesFile`，
   否则为 `$XDG_CONFIG_HOME/git/ignore`；相对路径直接判不一致），在两种大小写语义下用它（`-c core.excludesFile=…`，覆盖调用方本地值）
   查询每个已跟踪的相关文件；被忽略且不在调用方强制加入集合中 → `worktree_diverges`。查询同时带上调用方的 `info/exclude`，只会让
   被忽略的集合更大，且被它忽略的已跟踪文件必然在强制加入集合中，所以不会误判。用例
   `test_a_tracked_rule_file_a_fresh_repository_would_ignore_never_routes`，变异 `a2-inherited-excludes`。

**B. 规则 B 对真实 npm 树（happy-dom ×2、quill、eicrud）。**

3. **npm 别名。** lock 条目 key 的包名与条目 `name` 不同（如 `node_modules/string-width-cjs` 的 `name: string-width`），
   边的说明符为 `npm:<真名>@<范围>`。改为支持：磁盘 `package.json` 的 `name` 与条目 `name` 比较；范围取 `npm:` 之后、
   真名之后的部分，对落点版本判断；说明符点名的真名与落点条目的 `name` 不同则拒绝。别名不再报 `npm_alias_unsupported`。
   位置、版本、三方核对都不变，所以 T4 不变。
   **第 11 轮修订（复审阻塞 2）：** 包名绑定按**每一条入边**核对。落点的真名取 lock 条目的 `name`（缺省为位置名），workspace link
   取已核对的目标 manifest 的 `name`。普通说明符要求真名等于依赖名，只有显式 `npm:<真名>@<范围>` 才能绑定到另一个真名
   （用例 `plain-range-on-an-alias-location`、`test_a_scoped_npm_alias_is_captured`）。同一来源在多个字段声明同名依赖时，每个字段的
   范围各成一条边、都必须满足（`dependencies.x=^2` 不再被 `devDependencies.x=^1` 覆盖；optional 覆盖 dependencies 的 npm 规范化保留），
   用例 `dev-range-beside-a-dependency-range`。范围校验先解析 `||` 的全部分支再判断，任一分支语法非法即拒绝，与分支先后无关
   （`test_a_union_with_an_invalid_branch_is_refused_whichever_branch_comes_first`）。变异 `alias-binding`、`edges-per-declaration`、
   `union-all-branches`。
4. **peer 边。** npm（含 `--legacy-peer-deps`）会装出 peer 不满足的树，lock 记录的就是这个状态（实测：`rxjs` 不满足
   `@angular/*` 的 `^6.5.3`、`vitest` 不满足 `@vitest/ui`、`picomatch` 不满足 `fdir` 的可选 peer、`@webref/css` 的 peer
   `css-tree` 缺失）。改为：**只有 peer 边**（必需或可选）的「找不到落点」「未安装」「范围不满足」降为警告，记入
   `resolution_warnings`；落点存在时三方核对照旧要求磁盘版本等于 lock。普通、dev、optional 边完全不变：**第 4 轮复审的反例**
   （workspace 要 `x@2.0.0`、自己的子根缺了、根上有 `x@1`）走的是普通边，仍被拒（`range-not-met-by-the-root-copy`、
   `transitive-dependency-missing` 两个用例，及变异 `peer-only`）。第 5 轮复审 2.1（lock 不能把必需 peer 降成可选）仍成立：
   声明与 lock 源码条目逐项相同（含 `peerDependenciesMeta.optional`）的要求没有放宽，用例 `peer-required-in-source-optional-in-lock`
   仍被拒。放宽后，装出的仍是 lock 锁定的那棵树（T4），只是不再要求它满足 npm 自己都不强制的 peer 范围。
   **第 11 轮修订（复审阻塞 3）：** 三件事分开判定。①**范围满足性**：只有 peer 边的「范围不满足」和「lock 中根本没有落点」降为警告；
   ②**锁定位置完整性**：lock 给出了落点、该位置却没有安装，对必需边（peer 与否）一律拒绝，否则 Node 会继续向上找到祖先的另一版本
   （用例 `peer-location-missing-with-an-ancestor-copy`）；可选边缺失时沿查找顺序不能有任何顶替，否则拒绝，没有顶替的可选 peer 缺失
   记为警告；③**实际解析位置**：三方核对照旧。workspace 源码条目的 `version` 与其 `package.json` 不同，独立判为
   `lock_declaration_mismatch`，不再借 peer 警告放过（用例 `workspace-version-differs-behind-a-peer`）。警告带有限条样例
   （`resolution_warnings.samples`，写明来源、声明范围和落点）。变异 `peer-only`、`locked-location`、`workspace-version`。
5. **workspace 包提供的 bin。** `happy-dom-sr` 由 workspace 包（`link: true`）提供，包未构建时 npm 不建 `.bin` 链接。改为：提供者是
   workspace 链接时不要求 `.bin` 条目存在；条目存在时仍按 readlink 逐字核对（用例 `workspace-bin-entry-names-another-file` 仍拒）。
   该命令在检出里不存在，检查找不到它时按现有的缺工具归因处理，不会落到别的版本。
   **第 11 轮修订（复审阻塞 4）：** 上一句不成立——`.bin` 整个目录缺失时检查被整体跳过，workspace 豁免也没有排除祖先同名命令。
   改为从提供者推导预期命令：每个有已安装直接子包的 `node_modules` 层都要核对，不论其 `.bin` 目录是否存在（用例
   `whole-subroot-bin-directory-missing`）。workspace 豁免只在两点同时成立时生效：提供者全部是 workspace 包且其 bin 文件确实不存在
   （未构建），并且 npm 脚本 PATH 上更上层的任何 `node_modules/.bin` 都没有同名命令（用例
   `unbuilt-workspace-bin-with-an-ancestor-command`）。规则 D 的 importer 与 store 内 `.bin` 同样处理。变异 `bin-directory-missing`、
   `workspace-bin-ancestor`。
6. **同层多个提供者。** 根 `.bin/jest`、`.bin/playwright` 各有两个**直接子包**提供同名命令，rev 10 判歧义。改为：readlink 逐字等于
   同一 `node_modules` 层任一提供者的 bin 文件即接受，并记录被选中的提供者；指向更深层的包或非提供者仍拒绝。**第 5 轮复审**（rev 4
   复审 5）的反例——根 `.bin/rimraf` 指向 `../fstream/node_modules/rimraf/bin.js`——仍被拒（`bin-links-another-version`、
   `two-providers-but-a-deeper-file`，及变异 `p2-bin-target`）；交接后「实际可执行」的核对（rev 5 复审 3）不变。
   **第 11 轮修订（复审阻塞 5）：** 只核对第一层 readlink 不够：提供者的 bin 文件本身可以再链接到根的另一版本。捕获时与复制后都要求
   `.bin` 项的最终真实路径等于记录的 `file` 的真实路径，且位于所选提供者的真实目录内（用例
   `provider-file-jumps-to-the-root-version`，捕获与交接各一）。workspace 链接与 store 链接除逐字和词法核对外，还要求真实解析位置等于
   预期目标（用例 `test_a_declared_link_whose_real_target_differs_from_its_lexical_one_is_refused`）。另加「同一文件换一种写法」的
   篡改用例 `bin-link-respelled`，使逐字核对有独立的杀死用例。变异 `bin-ownership-capture`、`bin-ownership-copy`、`p2-link-target`、
   `p2-bin-target`。
7. **`node_modules` 顶层的点目录（eicrud 的 `.cache`）。** npm 包名不能以 `.` 开头，任何依赖都不会解析到这类目录，它们是运行器缓存。
   改为：任一 `node_modules` 层以 `.` 开头的**目录**不算遮蔽，照常复制、由 guard 监控（其改动按缓存处理，不计入安装放置的条目）；
   以 `.` 开头的**文件**仍按白名单判遮蔽（用例 `dot-file-next-to-the-packages`，变异 `p3-shadow`）。CommonJS 查找 `x.js`、`x.json`
   与 `x/` 并存的遮蔽问题只涉及合法包名，不受影响。改完后 eicrud 判为可路由的 `unsafe` / `install_drift`（80 处真实偏差）。
   **第 11 轮修订（非阻塞 3）：** 验收归因同步：任一层 `node_modules` 下以 `.` 开头的条目按缓存处理；直接位于 `node_modules` 下的
   普通文件或链接（`x.js`）按安装放置的条目处理，不能被当成缓存。

**C. 规则 D（optique）。**

8. **pnpm 10 shim 的真实模板。** pnpm 10.26.1 写出的 shim 与 rev 10 实现所按的模板不同（cygpath 段是多行的 `*CYGWIN*|*MINGW*|*MSYS*`
   分支，`else` 后没有空格），真实字节样例存于 `lh-review/probes/pnpm10-shim-sample.txt`，测试中的生成函数与之逐字节相同。改为按真实
   模板解析。shim 中的 `NODE_PATH` 是绝对路径（`/app/node_modules/.pnpm/...`），指向调用方原始的树，不在检出内、也不受 guard 监控，
   **仍然拒绝**，新原因码 `pnpm_shim_absolute_node_path`，归 `unsupported_layout`（可路由）。所以 optique 在阶段 1 仍会被路由，与阶段 0
   相同；放宽需要另行设计 shim 改写，不在本版范围内。
   **第 11 轮修订（复审阻塞 6）：** ①裸相对 `NODE_PATH` 由 Node 按进程工作目录解释，不能证明归属，判为不可路由的
   `bin_link_mismatch`（用例 `relative-shim-node-path`）；②解释程序限定为 `node`（用例 `shim-with-another-interpreter`）；
   ③一个 shim 的全部问题（目标归属、可执行、解释程序、`NODE_PATH`）都记录，不在绝对 `NODE_PATH` 处提前结束，于是错误目标这类
   安全问题按优先级压过可路由的 `pnpm_shim_absolute_node_path`（用例 `absolute-node-path-and-a-wrong-target`）。复制后的核对同样
   拒绝任何 `NODE_PATH` 与非 `node` 解释程序。变异 `shim-interpreter`、`shim-relative-node-path`。

**D. 第 11 轮复审新增条目（阶段 0/1 实现未落实的条件）。**

9. **规则 B 的 P1/P3（复审阻塞 7）。** ①安装记录中每个已安装的非 bundled 位置必须带有与 lock 相同的 `version`，类型必须一致
   （lock 是 link 时记录也必须是 `link: true` 且 `resolved` 相同），不再只在双方都有字段时比较（用例 `record-without-a-version`、
   `record-says-directory-for-a-link`）；②每个 workspace 源码条目都要有根级 `node_modules/<name>` 的 workspace link 条目
   （用例 `member-link-gone-everywhere`）；③已安装包目录内，除它自己的 `node_modules` 之外，任意深度出现的 `node_modules`
   都判遮蔽（Node 从文件所在目录开始查找，`helper/lib/node_modules/runner` 会先于锁定的 `helper/node_modules/runner` 命中，用例
   `extra-node-modules-inside-a-package`）；规则 D 的 store 包同样检查。变异 `record-version`、`record-link-type`、`member-link`、
   `nested-node-modules`。
10. **规则 D 的闭包（复审阻塞 8）。** ①每个已安装 store 包的必需依赖都必须已安装，不论父包经可选边还是必需边到达（用例
    `optional-parent-misses-its-required-child`）；②`link:` 目标的入库 `package.json` 的 `name` 必须等于依赖名（用例
    `workspace-target-named-otherwise`）；③store 内部实际核对的边也写入 `edges`，`edges_complete` 只在边集合确实完整时为真（用例
    `test_rule_d_records_the_store_edges_it_checked`）。变异 `d-required-closure`、`d-workspace-name`。
11. **预检的通用安全边界（复审阻塞 9）。** ①每种布局（包括会路由的独立多根与无 lock 布局）都检查每个根内的符号链接：绝对目标判
    `absolute_link`，真实解析离开工作区判 `link_escapes`，都是不可路由的 `unsafe`；正式捕获同样检查（用例
    `test_a_link_inside_a_root_that_leaves_the_workspace_never_routes`）。②根不是真实目录时不再读取其下任何元数据（npm 安装记录、
    pnpm 的 `.pnpm/lock.yaml`、`.modules.yaml`），先验证各级都是真实目录再读（用例 `test_the_install_record_below_a_linked_root_is_never_read`、
    `test_the_installed_pnpm_lock_behind_a_linked_store_is_never_read`）。③已安装 `package.json`、安装记录、`.modules.yaml` 的
    超限归 `read_bound`（`resource`），读取失败或格式错误归 `read_failed`（`inspection_failed`），都不再落成可路由的 `install_drift`
    （用例 `oversized-package-json`）。变异 `root-links`、`linked-root-no-read`、`read-bound`。
12. **P5/C1 的统一拒绝（复审阻塞 10）。** ①包装器维护**一个不可逆的完整性失败状态**：外层根扫描失败、删除或恢复失败、恢复确认失败、
    交接根的 guard 检查或复原失败，都立即进入该状态，之后的**所有**命令（supplied 与 derived）都以 `dependency_integrity` 拒绝（用例
    `test_an_outer_root_scan_that_fails_stops_every_later_command`、`test_a_guard_that_cannot_restore_stops_later_supplied_commands_too`）。
    ②外层根初始状态中的文件记录大小、mode、inode、mtime、ctime，链接记录目标与 inode，于是等长改写可见；放回候选后若已跟踪文件因
    `_put_back` 而换了 inode/时间，只在 Git 刚确认检出干净、且类型、大小、mode（或链接目标）相同时接受并更新基线（用例
    `test_a_same_length_rewrite_of_a_committed_root_file_is_seen_and_put_back`）。③每条命令结束时都先观察并记录交接根与外层根的变化
    （各行只记自己的增量），只在下一条 derived 之前和最后一条命令之后恢复，顺序为放回候选、外层根、交接根，再确认。变异
    `outer-scan-failure`、`integrity-state`、`outer-file-identity`。
13. **验收资格（非阻塞 4）。** 测试汇总只计已执行（passed、failed）的测试；全部 skipped、todo、pending 判 `no_tests_executed`。变异
    `executed-tests`。

**E. `f657bb39` 真实镜像结果带出的三处判定（待复审）。** quill、happy-dom ×2 在真实树上 `ready`、预检 `supported`；meriyah、ink-grid、
testem ×2、katex、sql-formatter 按预期路由；kea、koota `ready`。另三题：

14. **delegation 的根目录 lock。** 真实镜像的根目录也入库了 `package.json` 和 `package-lock.json`（只声明根自己的开发依赖），rev 11 的
    独立多根判据要求根目录没有任何 npm lock，于是落入 `unsafe` / `npm_unrecognised_roots` 不路由。改为：根目录可以有一个 npm lock，
    只要它的 `packages` 中没有任何位置、源码条目或 workspace link 落在某个子项目 `P` 之内（这样的 lock 不使任何 `P` 成为根的 workspace，
    第 4 轮复审 2 的「适用域」划分不变）；读不出或解析不了时按原规则不算独立。点名子项目的根 lock 仍落入 `npm_unrecognised_roots`
    （用例 `test_a_root_lock_that_claims_a_subproject_is_not_independent`）。独立多根仍只做通用安全检查，通用检查现在包含根内链接
    （第 11 条）。用例 `test_the_real_delegation_shape_is_an_independent_multi_root_layout`，变异 `independent-root-lock`、
    `independent-claimed`。
15. **eicrud：偏离的后果按偏离判。** 真实树有 80 处安装偏离，同时有 `.bin` 指向偏离后的版本等由偏离引起的发现，预检取了更高优先级的
    不可路由 `bin_link_mismatch`。规则：在 npm workspace 域（规则 B）里，只要捕获计划或根/子根安装记录的比对中出现 `install_drift`，
    计划内由安装状态推出的发现——`bin_link_mismatch`、`bin_missing`、`bin_not_executable`、`shadow_entry`、`workspace_link_mismatch`——
    一律按 `install_drift` 判定（原因文本保留原发现并注明「随安装偏离而来」）。**不折叠**的：计划之外的全部安全检查（根内链接离开工作区
    或为绝对路径、根下有入库文件、根不是真实目录、忽略规则来源、包管理器标记）、上限与读取失败（`resource`、`inspection_failed`，
    优先级本就更高）、以及与磁盘无关的 lock/声明不一致（`lock_declaration_mismatch`、`lock_incomplete`、`lock_invalid`）。为什么安全：
    路由去的普通模式直接使用镜像里原地的安装，不复制、不交接、不监控，这些发现所防的「把错误的工具交给检查」不会发生；它们本身就是
    安装偏离的证据，路由与否只决定用哪种模式运行，捕获照旧拒绝。没有偏离时这些发现仍是不可路由的 `unsafe`（第 4、5 轮复审的
    `.bin` 反例在没有偏离的树上仍拒绝且不路由）。根内绝对链接与偏离并存时仍以 `absolute_link` 不路由
    （用例 `test_a_link_leaving_the_workspace_still_outranks_the_drift_it_comes_with`）。用例
    `test_a_drifted_workspace_routes_as_install_drift_even_when_its_bin_follows_the_drift`，变异 `drift-consequences`。
16. **optique：预检与捕获用同一个判定。** 捕获原先抛出第一个发现（绝对 `NODE_PATH`，可路由），预检按优先级取了不可路由的
    `bin_link_mismatch`。原因有二：①同一命令有多个直接依赖提供时（pnpm 只链接其中一个），rev 11 要求恰好一个提供者；改为 shim 运行的
    文件逐字等于其中任一提供者的 bin 文件即接受，并按所选提供者核对归属（与第 6 条 npm 的规则相同，用例
    `test_one_of_several_pnpm_providers_may_own_a_shim`）；②捕获改为在同一组发现上按决策表的优先级取第一项（与预检相同的 `_rank`），
    不再取发现顺序中的第一项（用例 `test_the_capture_reports_the_finding_the_decision_table_ranks_first`）。真实形态（每个 shim 都有绝对
    `NODE_PATH`、一个命令两个提供者）在预检与捕获中都得到可路由的 `unsupported_layout` / `pnpm_shim_absolute_node_path`（用例
    `test_optique_shaped_shims_route_the_same_way_in_the_preflight_and_the_capture`）。变异 `capture-ranked`、`pnpm-provider-choice`。

**F. `ccd07b77` 真实镜像结果带出的三处判定（待复审）。** delegation 按第 14 条路由；另三类：

17. **包内发布的测试夹具（quill、happy-dom ×2）。** 第 9 条③对包内任意深度的 `node_modules` 一律判遮蔽，而真实树里有包自带的测试夹具：
    quill 的 `node_modules/eslint-import-resolver-webpack/node_modules/resolve/test/shadowed_core/node_modules`，happy-dom 的
    `node_modules/app-module-path/test/node_modules`。Node 从文件 F 查找时只看 F 的祖先目录中的 `node_modules`，所以包 `P` 的子目录
    `D` 下的 `D/node_modules`（不是 `P/node_modules` 本身）只影响 `D` 子树中的文件。规则：若 `D` 子树中没有任何 lock 安装位置，
    也没有该包自己入口所指的文件（`main`、`module`、`browser`、`exports` 的各个目标、`bin` 的各个目标——每个 `.bin` 项启动的都是某个
    提供者的 bin 目标），则允许并记警告 `nested_fixture_node_modules`（带 samples）；否则仍判 `shadow_entry`。包的 `package.json`
    读不出时不算夹具。规则 D 的 store 包同样处理。第 11 轮复审阻塞 7 的反例（`helper/lib/node_modules/runner`）在 `lib/` 有该包运行的
    入口时仍被拒（用例 `extra-node-modules-inside-a-package`，夹具中 `helper` 的 `main` 为 `lib/index.js`）。用例
    `test_a_published_fixture_node_modules_is_a_recorded_warning`、`test_a_nested_node_modules_beside_what_the_package_runs_is_a_shadow`
    （`bin`、`main`、`exports` 目标三种），变异 `fixture-entries`、`fixture-allowed`。残余风险：包在运行时按字符串拼出的路径动态加载
    `D` 下的文件（不经入口）不在入口集合里；这类加载也同样可以绕过 lock，不是本规则新增的面。
18. **pnpm 包自己的 bin（optique 的 esbuild）。** pnpm 会把包自己的 bin 链进它自己的 `node_modules/.bin`（实测
    `node_modules/.pnpm/esbuild@0.25.12/node_modules/esbuild/node_modules/.bin/esbuild` 执行 `"$basedir/../../bin/esbuild"`，即 esbuild
    `package.json` 中 `"bin": {"esbuild": "bin/esbuild"}`）。规则：`<pkg>/node_modules/.bin/<cmd>` 的合法提供者还包括拥有该
    `node_modules` 的包本身，shim 运行的文件须逐字等于它自己 bin 映射中的文件并位于它的目录内；这些命令存在时核对，不存在时不要求
    （pnpm 只在部分情况下这样链接）。用例 `test_a_store_packages_own_bin_shim_is_accepted`、
    `test_a_store_packages_own_bin_shim_must_run_its_own_bin_file`，变异 `pnpm-own-bin`。
19. **折叠推广到可路由的布局限制码，捕获按优先级覆盖全部检查。** 第 15 条只在 `install_drift` 时折叠。推广为：同一布局的发现中只要有
    可路由的码——可路由的 `unsafe` 子码（`install_drift`、`nested_install_record`、`root_not_ignored`）或任何 `unsupported_layout` 码
    （如 `pnpm_shim_absolute_node_path`、`range_unsupported`）——计划内由安装状态推出的 `bin_link_mismatch`、`bin_missing`、
    `bin_not_executable`、`shadow_entry`、`workspace_link_mismatch`、`pnpm_store_mismatch` 都折叠进其中按决策表排第一的那个码。
    理由同第 15 条：路由后普通模式使用镜像原地的安装，不复制、不交接、不监控。计划之外的通用安全检查（根内链接、根下入库文件、
    根类型、忽略规则来源、标记）、上限与读取失败、lock 与声明的不一致都不折叠。**这改变了第 11 轮修订中第 8 条③的结论**：错误的
    shim 目标与绝对 `NODE_PATH` 并存时，现在按 `pnpm_shim_absolute_node_path` 路由（用例
    `test_a_wrong_shim_beside_an_absolute_node_path_routes_with_the_layout_limit`）；没有可路由码时，错误 shim 仍是不可路由的
    `bin_link_mismatch`（用例 `test_a_wrong_shim_without_a_routing_finding_still_does_not_route`）。正式捕获改为收集资格检查的
    全部发现（含计划外的根内链接和 P6），再按与预检相同的 `_rank` 取第一项作为原因：eicrud 镜像中手工建的
    `cli/node_modules/@eicrud/shared -> /app/shared` 让预检与捕获都给出不可路由的 `absolute_link`（用例
    `test_a_link_leaving_the_workspace_still_outranks_the_drift_it_comes_with`；eicrud 因此保持 LH，这是设计未授权放宽绝对链接时的
    保守结果）。optique 的真实形态在预检与捕获中都是可路由的 `pnpm_shim_absolute_node_path`。变异 `drift-consequences`（现为折叠总开关）、
    `capture-ranked-all`。

**G. 第 12 轮复审的修订（待复审）。** 第 14、15、16、18 条与第 19 条的优先级调整已被接受；下面逐项回应 8 个阻塞项，每项先写出复现
复审反例的测试（在 `3ab51964` 上失败），再改代码，并有独立变异。

20. **A2：`info/exclude` 中的取反规则（阻塞 1）。** `info/exclude` 的优先级高于 `core.excludesFile`，其中的 `!pattern` 可以把继承规则忽略的
    文件重新包含，而新仓库没有调用方的 `info/exclude`。调用方公共目录的 `info/exclude` 只要含有任何有效的取反规则，即判
    `worktree_diverges`；其余普通规则只会让调用方视角忽略得更多，由第 2 条的差集处理。用例
    `test_a_negation_in_info_exclude_cannot_hide_an_inherited_rule`，变异 `a2-info-exclude-negation`。
21. **bin 完整性（阻塞 2）。** ①npm 提供者的 bin 映射同时取自 lock 和包自己的声明（已安装包的 `package.json`，workspace 为入库
    `package.json`），两者规范化后必须相同，不同即 `bin_link_mismatch`，并按两者的并集推导应有命令（用例
    `installed-bin-not-in-the-lock`、`workspace-bin-only-in-its-manifest`，变异 `bin-map-consistency`）；②规则 D 的每个 `.bin` 位置先验证是
    真实目录（链接即 `shadow_entry`），再区分命令是否必须存在（用例 `bin-directory-as-a-link`，变异 `d-bin-directory-link`）。
22. **P2 实际目标（阻塞 3）。** ①`.bin` 的最终文件必须属于所选提供者本身：位于其真实目录内，且不在其任何 `node_modules` 之下（嵌套安装是
    另一个包；用例 `provider-file-inside-a-nested-install`，变异 `nested-install-owner`）；②所有真实路径改用严格解析（任一组件不存在即失败），
    并要求原路径按写法可以到达（`.bin` 项可执行性在原路径上判断，链接目标要求原路径是目录），于是 `missing/../real-cli.js` 这类只在规范化后存在的
    路径被拒（用例 `provider-file-through-a-missing-component`，变异 `strict-resolution`）。捕获、writer 与复制后核对一致。
23. **第 17 条夹具例外收紧（阻塞 4）。** 夹具必须同时满足：①`D` 相对包目录的第一级是发布测试目录名之一（`test`、`tests`、`__tests__`、`spec`、
    `specs`、`fixtures`、`__fixtures__`）；②`D` 子树中没有 lock 安装位置；③包的入口（`main`、`module`、`browser`、`exports`、`bin`）没有任何
    目标落在该测试目录内，`exports` 的通配模式只要前缀覆盖该目录即不算夹具；④包在该测试目录之外的源码文件（`.js`/`.cjs`/`.mjs`/`.ts`/`.json`
    等，有文件数与总字节上限，超限即不算夹具）中没有任何相对说明符指向该目录（静态 `require`/`import` 与字符串拼接的相对路径都算）。
    第 11 轮原始反例 `helper/lib/node_modules/runner`（`lib` 不是测试目录）恢复为 `shadow_entry`；静态导入（`index.js` → `./test/use` → `runner`）
    与通配 `exports` 指向 `test/` 的变体都被拒。quill 的 `resolve/test/shadowed_core/node_modules`、happy-dom 的
    `app-module-path/test/node_modules` 满足①–③；若这两个包在测试目录之外的源码中有指向 `test/` 的相对路径，④会让它们重新被拒，
    这需要在真实镜像上确认。变异 `fixture-test-directory`、`fixture-wildcard`、`fixture-entries`、`fixture-allowed`。
24. **规则 D 闭包（阻塞 5）。** ①store 边的 `present` 以链接实际存在并核对通过为准，不再以目标 store 包存在为准；②可选子依赖的链接缺失时，
    若私有提升层 `.pnpm/node_modules/<name>` 存在（Node 会继续查到这里）即拒绝（用例 `optional-child-link-missing-with-a-hoisted-substitute`、
    `test_an_optional_store_child_that_is_absent_is_recorded_as_absent`）；③importer 的普通说明符要求解析到的真名等于依赖名，只有显式
    `npm:<真名>@<范围>` 才可绑定到另一真名（用例 `ordinary-importer-name-bound-elsewhere`）。变异 `d-optional-substitute`、`d-present-real`、
    `d-name-binding`。
25. **元数据安全读取（阻塞 6）。** ①读取任何已安装 `package.json` 前逐级验证路径都是真实目录，不经链接祖先读取（规则 D 中链接形式的 store 目录直接
    判 `store_not_pure`，不当作已安装，用例 `test_a_store_package_behind_a_link_is_never_read`）；②捕获先做根内链接检查，再做任何资格读取；
    ③已装 pnpm lock 的比较先比大小，大小相同才在入库 lock 的长度内读取；旧布局嵌套 `.pnpm` 先验证是真实目录；④`.modules.yaml` 不是映射判
    不可路由的 `pnpm_store_mismatch`，入库 lock 不是映射判 `lock_invalid`；⑤shim 超限归 `read_bound`、读取失败归 `read_failed`，不再归入可被
    折叠的 `bin_link_mismatch`（用例 `test_an_oversized_shim_is_a_bound_even_beside_a_layout_limit`）。变异 `store-directory-link`、
    `modules-not-a-map`、`shim-read-bound`。
26. **第 19 条折叠与排序边界（阻塞 7）。** ①由 lock 与入库 manifest 即可判定的 workspace 声明错误（link 指向不存在的 workspace、目标名称不符、
    目标未入库）改用独立原因码 `workspace_declaration_mismatch`，不在折叠集合内；只有磁盘上链接本身的错误仍为 `workspace_link_mismatch`
    （用例 `workspace-name-wrong-beside-an-absolute-node-path`，变异 `declaration-code`）；②P6 的全部失败路径都进入排序，不只第一条
    （用例 `test_a_rule_b_ignore_failure_ranks_every_path_not_only_the_first`，变异 `p6-all-paths`）。
27. **P5 恢复确认（阻塞 8）。** ①外层根初始状态中的每个文件记录 sha256；身份变化的文件只有在大小、mode 相同且内容摘要与初始相同时才更新基线，
    不再以 Git 干净为证据（`assume-unchanged` 可以隐藏改写；用例 `test_a_rewrite_git_does_not_report_is_not_accepted_as_put_back`，变异
    `p5-content-proof`）；②处于 `materialized_watched` 的观测在每个恢复边界（含最后一条命令之后）都做：放回前用预期条目核对副本（含 workspace
    链接指向的入库包），不符即该行不具验收资格；然后放回候选、恢复外层根与交接根，最后再核对一次预期条目，不符即进入完整性失败状态（用例
    `test_the_last_check_gets_its_final_put_back_and_confirmation`，变异 `final-boundary`）。

**H. 第 13 轮复审的修订（待复审）。** 6 个阻塞项逐项回应，每项先有复现反例的测试（在 `7a1dd316` 上失败），并有独立变异。另更正第 22 条与
第 27 条的变异描述：「严格解析」与「原路径按写法可达」两道检查拦同一棵树，任一单独都能拦住，没有可被单点变异杀死的形式，变异脚本中以注释说明；
`final-boundary` 变异只去掉放回前的核对；该用例新增的「工作区 manifest 恢复为提交时的字节」断言只证明最终放回发生，不证明恢复后的核对
（第 14 轮非阻塞 3）。恢复后核对由第 41 条的独立用例保护。

28. **规则 D 可选 importer 边的祖先替代（阻塞 1）。** 任何缺失的可选 importer 依赖（普通名称、显式 `npm:` alias、`link:` 都算）沿该 importer 的
    完整查找路径（`lookup_directories`）检查：除预期位置外有任何同名条目即拒绝（`pnpm_store_mismatch`）。用例
    `optional-alias-importer-answered-by-an-ancestor`（嵌套 importer `packages/core/child` 的 `tiny: npm:other@^2.0.0` 缺失，祖先
    `packages/core/node_modules/tiny` 会作答），变异 `d-optional-ancestor`。
29. **夹具的真实运行入口（阻塞 2）。** 在第 23 条之外再加两条：①包内（测试目录之外）任何符号链接——包括入口文件本身——的严格解析结果落在
    该测试目录内即不算夹具（用例 `fixture-reached-through-a-linked-entry`，变异 `fixture-linked-entry`）；②夹具 `node_modules` 中只要有任何
    lock 中出现过的包名（Node 内建模块名除外：裸 `require` 对它们永远返回内建模块），就不算夹具——无论该目录经何种路径（包括字符串拼接的
    相对导入，静态扫描看不到）被到达，被锁定的版本都不会被顶替（用例 `fixture-holding-a-locked-name`，变异 `fixture-locked-names`）。
    夹具中只能有不在 lock 中的包名，于是即使测试目录的代码被运行，也只会得到 lock 根本不提供的包，而不会改变任何锁定依赖的解析。
30. **npm 声明错误在磁盘检查之前判定（阻塞 3）。** ①workspace link 的目标名称与入库 manifest 的核对移到磁盘状态检查之前（用例
    `workspace-declaration-with-its-link-missing`，变异 `link-declaration-first`）；②workspace 源码条目在 lock 中的 `bin` 与入库 `package.json`
    的 `bin` 不同，改用独立的不可折叠原因码 `bin_declaration_mismatch`（只在严格布局中强制），不再写成会被折叠的 `bin_link_mismatch`
    （用例 `bin-declaration-conflict-beside-drift`、`workspace-bin-only-in-its-manifest`，变异 `bin-declaration`）。已安装包的 `package.json`
    与 lock 之间的 bin 差异仍是安装状态的差异（`bin_link_mismatch`）。
31. **A2 识别首行 BOM（阻塞 4）。** 判断取反规则前先去掉规则文件开头的 UTF-8 BOM，与 Git 的读法一致（用例
    `test_a_negation_after_a_byte_order_mark_is_still_a_negation`，变异 `bom-negation`）。
32. **交接的 workspace 命令（阻塞 5）。** 交接后对每个 `.bin` 项最终落在捕获根之外（即候选自己的 workspace 源码中）的命令文件记录 sha256，
    取自封存的候选检出，候选提交本身的修改因此保留；每个恢复边界的放回前核对、放回后确认，以及每条派生检查启动前都比对，不同即进入完整性
    失败状态（放回前的不同使该行不具验收资格）。用例 `test_a_handed_workspace_command_rewritten_behind_git_stops_the_next_check`，变异
    `workspace-commands`。
33. **T6 链接祖先（阻塞 6）。** ①旧 pnpm 布局中不是真实目录的根，记 `root_not_directory` 后不再检查其下任何标记或 lock（不经链接读取）；
    npm workspace 子根、独立多根与规则 D 的标记检查也先确认根是真实目录；②规则 D 的私有提升层 `.pnpm/node_modules` 不是真实目录时判
    `store_not_pure`，其下的链接与 shim 都不再查看。用例 `test_a_linked_old_pnpm_importer_root_is_never_read_through`、
    `test_a_linked_hoisted_layer_is_refused_before_anything_below_it_is_read`，变异 `legacy-linked-root`、`hoist-linked`。

34. **夹具扫描只看会被加载的代码（`7a1dd316` 真实镜像，happy-dom 的 madge）。** madge 的 `test/cjs/node_modules` 被拒，是因为第 23 条④
    把 `package.json`（其 `scripts` 中的 `mocha test/*.js`、`./test/output.sh`）当作源码扫描；这些开发脚本和 CHANGELOG 在消费方的安装里不会被
    运行或加载。改为只扫描 Node 作为代码加载的文件（`.js`、`.cjs`、`.mjs`、`.jsx`、`.ts`、`.cts`、`.mts`、`.tsx`）；`package.json` 只经
    入口字段（`main`、`module`、`browser`、`exports`、`imports`、`bin`）参与判断，`scripts`、依赖字段与文档都不参与。代码中指向测试目录的
    相对路径仍使其不算夹具（用例 `test_a_fixture_the_packages_code_requires_is_a_shadow`），scripts 与文档指向它仍算夹具（用例
    `test_a_fixture_named_only_by_scripts_and_documents_is_a_fixture`）。变异 `fixture-scan-code-only`。第 29 条②（夹具中不得有 lock 包名）
    不变：若 madge 的 `test/cjs/node_modules` 中有 lock 包名，happy-dom 仍会被拒，原因文本会带路径。
    happy-dom 真实树中包子目录下的四处 `node_modules` 都按这些规则放行，各有正例（`test_every_fixture_shape_of_the_real_happy_dom_tree_is_accepted`）：
    `madge/test/cjs/node_modules`、`app-module-path/test/node_modules`、`resolve/test/shadowed_core/node_modules`（`util` 为内建名）、
    `resolve/test/resolver/symlinked/_/node_modules`。最后一处的直接父目录是 `_`，判定看的是相对包目录的第一级（`test`）；第 29 条①只统计
    测试目录之外的链接，测试目录内部互指的链接不改变包外代码的解析。

35. **按 npm 的规则规范化包自己的 bin（`f21a1498` 真实镜像，happy-dom 的 editorconfig）。** editorconfig 1.0.4 没有 `bin` 字段，只有
    `directories.bin: "./bin"`；npm 安装时按该目录展开命令并写入 lock，于是 lock 的 `bin` 与包自己的 `package.json` 字面不同，被判为
    `bin_link_mismatch`。改为先按 npm 的规则规范化包自己的 bin，再与 lock 比较：①`bin` 为字符串时，命令名取包名去掉 scope 后的最后一段；
    ②没有 `bin` 而有 `directories.bin` 时，该目录必须是包内的真实目录（相对路径、不越出包、整条路径不经链接），其中每个普通文件
    （不跟随链接，跳过以 `.` 开头的文件）对应一条 `{文件名: <目录>/<文件名>}`；目录不存在按没有命令处理，取值不是字符串或越出包按畸形处理；
    ③路径去掉前导 `./` 并做 posix normpath。workspace 源码条目（`bin_declaration_mismatch`）、npm 已安装包与规则 D 的 bin 推导都用同一规范化，
    `directories.bin` 目录也计入夹具判定的入口字段。规范化后仍不同照旧拒绝。用例
    `test_a_bin_map_npm_normalises_matches_the_lock`（editorconfig 形态、scope 包的字符串 bin）与
    `test_a_bin_map_that_still_differs_after_normalising_is_refused`（目录有两个命令而 lock 只记一个），变异 `bins-directories`、
    `bins-string-scope`。lead 对 happy-dom（70 条）与 quill（79 条）bin 项的扫描在这些规则下没有差异。

**I. 第 14 轮复审的修订（待复审）。** 4 个阻塞项逐项回应，每项先有复现反例的测试（在 `a75825bf` 上失败），并有独立变异。不扩大支持的布局，
不改路由优先级。

36. **发布夹具的入口补齐（阻塞 1）。** 第 34 条只看外层 `package.json` 与代码文件，漏了三条 Node 的正常解析路径，现均补上：
    ①包内子目录自己的 `package.json`（Node 加载该目录时读它的 `main`）：其入口字段按所在目录解析，落进测试目录即不算夹具；读不了（超出上限）
    按不算夹具，JSON 畸形的 manifest Node 本身拒绝加载，不计；开发脚本与文档仍不扫描。②夹具里的文件形式：裸名 `X` 也由
    `node_modules/X.js`、`X.json`、`X.node` 回答，因此 `runner.js` 与锁定名 `runner` 同名，按第 29 条②拒绝；scope 内成员同理。
    ③夹具目录本身或其中的 scope 是链接（或其上任一级不是真实目录）时，它回答什么取决于链接指向哪里，不算夹具。规则 D 用于第 29 条②的锁定
    名集合加上 snapshot 依赖中出现的名字（只在 snapshot 里出现的 alias）。用例 `test_round_14_counterexamples_are_refused_without_routing`
    的 `fixture-behind-a-subdirectory-manifest`、`fixture-file-named-after-a-locked-package`、`fixture-root-linked-to-the-root-install`、
    `fixture-root-linked-to-unlocked-names`（经链接列出只有未锁定名，仍拒绝：不经链接读取）、`fixture-scope-linked-elsewhere`，以及 `test_a_fixture_holding_a_name_only_a_snapshot_uses_is_refused`（对照
    `test_a_snapshot_alias_is_captured`）；变异 `fixture-subdir-manifest`、`fixture-file-forms`、`fixture-linked-root`、`fixture-linked-scope`、
    `pnpm-snapshot-names`。happy-dom 的四处夹具目录本身都是真实目录（`symlinked/_/node_modules` 里的链接是其中的成员，不是目录本身），
    成员名（`a.js`、`foo.js` 等文件形式按 `a`、`foo` 计，`installed-module`，内建名 `util`）按 lead 的列举不在 lock 中，正例
    `test_every_fixture_shape_of_the_real_happy_dom_tree_is_accepted` 不变。
37. **workspace bin 声明的规范化失败（阻塞 2）。** workspace 源码条目比较时，lock 与入库 manifest 任一侧无法规范化（例如以点开头的命令名）
    都记 `bin_declaration_mismatch`，两侧同时失败不再视为一致；该码不折叠。用例 `workspace-bins-both-unnormalisable-beside-drift`，变异
    `bin-declaration-unnormalisable`。
38. **交接的 workspace 命令固定真实位置（阻塞 3）。** 第 32 条的身份由「内容摘要」扩为「提供者、相对检出的严格真实路径、内容摘要」三元组，
    在同样三个位置比较。相同字节的另一份文件（包内链接改指孪生文件）会从另一个 importer 解析依赖，现在进入完整性失败状态。基线仍取自封存
    候选，候选提交自身的修改照旧保留。用例 `test_a_handed_workspace_command_moved_to_a_twin_file_stops_the_next_check`，变异
    `workspace-command-location`。
39. **`directories.bin` 按 npm 递归展开（阻塞 4，修正第 35 条）。** 与 npm 10 的 read-package-json-fast 一致：递归走入子目录，每个普通文件是一条
    命令（命令名为文件名，路径为相对包的完整路径），以点开头的名字、链接与其它文件类型跳过。目录不存在按没有命令处理（与 npm 相同）；目录
    存在但路径上有链接或非目录、越出包、为包根本身、两个文件同名争一条命令（npm 取决于遍历顺序）、超出遍历上限（10000 项、32 层），都不推导
    而拒绝（`bin_link_mismatch`，workspace 源码处为 `bin_declaration_mismatch`）。用例 `test_directories_bin_is_walked_as_npm_walks_it`（子目录
    命令、目录不存在）与 `directories-bin-missing-a-nested-command`、`directories-bin-through-a-link`、`directories-bin-with-one-command-twice`；
    变异 `bins-directories-recursive`、`bins-directories-link`、`bins-directories-twins`。editorconfig 的 `bin/` 只有一层普通文件，正例不变。
40. **变异脚本（非阻塞 1）。** `bin-declaration` 的失效锚点已更新；`mutate()` 替换失败时在日志中写 `ANCHOR_MISSING` 并以非零状态中止整个脚本，
    不再对未变异的副本跑测试。
41. **测试精度（非阻塞 2、3）。** 夹具相关用例改用不在 lock 中的 `fixture-only`，`fixture-test-directory` 与 `fixture-wildcard` 因而各自可被杀死；
    更正链接入口用例的注释；madge 形态的反例改为 `lib/api.js` 加载 `test/cjs/x.js`，它确实在夹具子树内。新增
    `test_a_put_back_that_reports_success_is_still_confirmed`：放回报告成功但实际未放回时，恢复后核对必须拦下后续检查（变异
    `confirmation-after-put-back`；用例同时断言第一条检查确实在受监视的副本上运行，避免交接失败使其空过）。`directories-bin-with-one-command-twice`
    让 lock 恰好记下某种遍历顺序会保留的那个文件，因而只有同名检查能拦下（变异 `bins-directories-twins`）。

**J. 第 15 轮复审的修订（待复审）。** 第 14 轮的声明错误路由与跨检查命令身份已关闭。下面回应 3 个阻塞项与非阻塞 1、3；每项先有复现反例的测试
（在 `782c8f46` 上失败），并有独立变异。不扩大支持的布局，不改路由优先级。

42. **交接命令到其包之间的查找目录（阻塞 1）。** 包内子目录中的命令（`tools/bin/sub/core-cli`）从自己所在目录向上查找依赖，先经过
    `tools/bin/sub/node_modules`、`tools/bin/node_modules`、`tools/node_modules`，才到捕获边的起点（包自己的 `node_modules`）。P5 的
    「捕获解析会先查找的根」因此加入每个交接的 workspace 命令从其真实目录到所属包之间的这些目录；候选的初始根命中它们时，与既有规则一样记
    `candidate_resolution_root`，不交接。判定发生在副本放置之前，经捕获链接（如 `packages/cli/node_modules/@demo/core`）的路径按清单记录的
    链接目标解析，其余按封存候选的真实路径。用例 `test_a_candidate_root_between_a_workspace_command_and_its_package_blocks_the_hand_over`，
    变异 `p5-command-roots`、`p5-command-through-links`。
43. **捕获时悬空的夹具链接（阻塞 2）。** `os.walk` 把悬空链接列为文件，第 36 条③的链接检查因此看不到它。现在包内任何名为 `node_modules`
    的链接（不论当时指向是否存在）都作为嵌套根参与判定，按第 36 条③不算夹具。用例 `fixture-root-dangling-at-capture`，变异
    `fixture-dangling-root`。
44. **链接形式的子目录 manifest（阻塞 2）。** 子目录的 `package.json` 不是普通文件（例如链接）时，Node 会经链接读取它，其入口去向无法不经链接
    判定，按不算夹具处理。用例 `fixture-behind-a-linked-subdirectory-manifest`，变异 `fixture-linked-subdir-manifest`。
45. **空 bin 映射（阻塞 3，修正第 39 条）。** 与 npm-normalize-package-bin 一致：`bin` 为假值（缺省、`null`、`""`、`false`、`0`）、类型不可用
    （`true`、数字）或为空对象 `{}` 时，npm 删除该字段并改读 `directories.bin`；本检查同样处理，入口推导（夹具判定）使用同一规则。非空对象中若有
    npm 会跳过的条目，仍按无法规范化拒绝。规则 D 按 pnpm 的读法（`@pnpm/package-bins` 只在 `bin` 为假值时读 `directories.bin`，`{}` 即没有命令）。
    用例 `empty-bin-object-beside-directories-bin`、`null-bin-beside-directories-bin`（本地 `tool@2.0.0` 的命令未入 lock，`packages/a` 的脚本
    会落到根的 `tool@1.1.0`）、`test_an_empty_bin_map_is_dropped_before_directories_bin_as_npm_does`（完整记录时 `ready`）、
    `test_pnpm_keeps_an_empty_bin_map_and_reads_no_directory`；变异 `bins-drop-empty-object`、`bins-drop-null`、`bins-pnpm-empty-object`。
46. **lock 映射字段的类型（非阻塞 1）。** pnpm importer 的依赖字段、snapshot 本身及其 `dependencies`、`optionalDependencies` 必须是映射或缺省，
    否则记 `lock_invalid`（不路由）。另外，npm 与规则 D 的计划推导中出现的 `TypeError`、`AttributeError`、`KeyError`、`ValueError`、
    `RecursionError` 都记为 `read_failed`（保持 LH），不再逃出预检与捕获；这一层在前面的类型检查之后，作为纵深保护，没有可单独变异杀死的
    形式。用例 `test_a_snapshot_field_that_is_no_map_is_a_finding_not_an_exception`，变异 `pnpm-snapshot-shape`。
47. **测试精度（非阻塞 3）。** snapshot alias 夹具反例改为断言预检的完整状态、原因与路由；空 bin 反例直接使用双版本 `tool` 布局，覆盖祖先同名
    命令的回退。非阻塞 2（writer 与验证交接对 npm workspace 命令链接的接受范围不同）只影响可用性，本轮未改。
48. **锁定的内建同名包（阻塞 2，修正第 29 条②）。** 第 29 条②对 Node 内建模块名的豁免取消：`require('buffer/')` 这类带路径的写法绕过内建模块，
    去 `node_modules` 查找实际安装的包，夹具中的同名包因此可以替代锁定版本。现在夹具中出现任何 lock 中的包名（含内建同名）都不算夹具；
    未被锁定的内建名（resolve 的 `test/shadowed_core/node_modules/util`）本来就不与锁定名重合，照旧放行。lead 已核对 quill、happy-dom×2 的
    lock 中没有任何 `node_modules/util` 位置。用例 `test_a_locked_package_named_like_a_built_in_is_no_fixture_exemption`，变异
    `fixture-built-in-locked`。

**K. 第 16 轮复审的修订（待复审）。** 第 15 轮三个原始反例已修复。下面回应 2 个阻塞项与非阻塞 1、2；每项先有复现反例的测试（在 `6244bd34`
上失败），并有独立变异。不扩大支持的布局，不改路由优先级。

49. **交接前按放置后的文件系统解析命令路径（阻塞 1，修正第 42 条）。** 第 42 条在副本放置前只展开一次清单记录的链接，再按候选的磁盘严格解析；
    命令路径若经候选自己的链接再次进入副本（如入库链接 `dist/cli.js` 指回 `packages/cli/node_modules/@demo/core/...`），严格解析失败，该命令被
    跳过，其查找目录因此没有计入。现在逐个路径分量解析，与副本放置后的文件系统一致：位于捕获根内的分量按清单的条目表（目录、文件，链接按记录的
    目标）读取，其余按候选检出读取（链接照常展开，绝对链接须在检出之内），两者可任意交替，跳数有上限。命令的真实文件与提供者都按此解析。用例
    `test_a_command_resolved_back_through_the_copy_still_counts_its_lookup_roots`（入库链接经副本返回；`bin: null` 且 `directories.bin` 的命令被
    候选改成经副本返回的链接），变异 `p5-command-copy-entries`、`p5-command-candidate-links`。
50. **夹具内更深层的 `node_modules`（阻塞 2）。** 判定一个夹具时，不跟随链接地遍历其整个子树，其中每一层 `node_modules`（包括夹具包自己的
    依赖目录）都须是真实目录，其中的 scope 不得是链接，成员名（含文件形式）不得是 lock 中的包名；任何一层不满足即不算夹具。用例
    `deeper-fixture-root-linked-away`、`deeper-fixture-root-holding-a-locked-file`、`deeper-fixture-scope-linked-away`，正例
    `test_a_deeper_fixture_root_of_unlocked_names_is_still_a_fixture`；变异 `fixture-deeper-roots`、`fixture-deeper-linked`。
51. **importer 依赖字段的类型提前核对（非阻塞 1）。** 收集 workspace 链接之前即核对每个 importer 的 `dependencies`、`devDependencies`、
    `optionalDependencies` 为映射或缺省，否则记 `lock_invalid`。用例 `test_an_importer_field_that_is_no_map_is_a_finding_not_an_exception`
    （三个字段），变异 `importer-shape-early`。
52. **规则 D 的夹具入口推导用 pnpm 的 bin 规则（非阻塞 2）。** 入口推导与命令推导使用同一包管理器语义：规则 D 中 `bin: {}` 不读
    `directories.bin`，该目录因此不是入口。用例 `test_pnpm_reads_a_package_entries_with_its_own_bin_rule`，变异 `fixture-entries-pnpm`。
53. 非阻塞 3（孪生 workspace 命令测试补入不同 `tiny` 版本的嵌套 importer）本轮未做，现有用例已能证明真实位置的保护。

**L. 第 17 轮复审的修订（待复审）。** 第 16 轮的夹具深层检查已关闭。下面回应剩余 1 个阻塞项的两种情形与非阻塞 1、2；每项先有复现反例的测试
（在 `e963d0c2` 上失败），并有独立变异。不扩大支持的布局，不改路由优先级。

54. **命令路径的链接数上限（阻塞 1，修正第 49 条）。** 第 49 条把一条路径上的捕获链接与候选链接合计限制在 32 个，超过即跳过该命令，其查找目录
    因而缺失；而 Linux 一条路径可以跟随 40 个链接，33–40 个链接的命令能正常运行。现在上限与 Linux 的 MAXSYMLINKS 一致（40）；超过上限时不再
    跳过，而是判定该命令的查找目录「未定」：此时候选的任何初始根都视为会被查找，有初始根即 `candidate_resolution_root`，不交接。用例
    `test_command_lookup_roots_follow_every_link_a_path_may_take_and_no_more`（33、40、41 个链接）与端到端的
    `test_a_long_link_chain_to_a_command_still_counts_its_lookup_roots`（32、33、40；本机系统跟随不了的链接数会跳过，Linux 上全部执行）；
    变异 `p5-command-hop-bound`、`p5-command-undecided`、`p5-command-undecided-blocks`。
55. **Node 与系统解析不同的命令路径（阻塞 1）。** Node 的 `fs.realpathSync`（CommonJS 主模块的解析）先规范化路径，展开链接时把链接目标与剩余
    部分拼接后再规范化，因此链接目标中的 `current/..` 在 `current` 被解析之前就已折叠；系统则先跟随 `current` 再处理 `..`。命令文件与提供者
    现在按两种读法各解析一次（`_resolved_before_copy` 的 `lexical`），两者不一致即判定查找目录未定，按第 54 条处理，不再只取系统的读法。用例
    `test_command_lookup_roots_are_undecided_where_node_and_the_system_part` 与端到端的
    `test_a_command_path_node_reads_otherwise_than_the_system_is_not_handed_over`，变异 `p5-command-node-reading`。
56. **`bin: null` 改链用例的区分度（非阻塞 1）。** 候选的干扰文件移到只有改链后的命令才会查找的 `tools/src/node_modules`，并新增只在旧目录
    `tools/bin/sub/node_modules` 放干扰文件的正例（应交接）。不跟随候选链接的变异 `p5-command-candidate-links` 现在被这两个参数各自单独杀死。
57. **importer 依赖字段的显式 `null`（非阻塞 2，补充第 46、51 条）。** 三个依赖字段为映射、缺省或显式 `null`；`null`（YAML 中只写字段名）与缺省
    相同，表示没有依赖，不是畸形。用例 `test_an_importer_field_written_as_null_reads_as_absent`。非阻塞 3（孪生命令测试的双版本 importer）
    本轮仍未做。

非阻塞项：恢复前核对与 `package.json` 解析对过深嵌套的 JSON（`RecursionError`）按读取失败处理；最后一条命令的测试增加了恢复后原始字节的断言。

尚未处理的非阻塞项：P6 中根目录带斜杠与不带斜杠查询的统一、旧布局中已声明但磁盘缺失的 workspace link 的专门用例、v1 writer identity
兼容测试（非阻塞 5）；正文 §3.3/§3.4 与验收表尚未逐条并入本节（非阻塞 6，本节即当前语义）；真实镜像最终验收（非阻塞 7）。

不变的部分：P4 的 Git mode、P6 的取反判定与规则来源、C1 的交接状态表，以及决策表的优先级。

## rev 10 相对 rev 9 的变化

第 9 轮复审：上轮两处属性来源已解决；剩下的阻塞项收敛到配置枚举方式（`lh-review/codex-review-rev9-astra63.md`）。本版：
- 配置改为**一次** `git config --list --null --show-scope --show-origin --no-includes` 读取全部记录，逐条检查，
  不按作用域分别查询（分别加 `--global` 会漏掉同时存在的 XDG 全局配置；本机 Git 2.54.0 已验证）；
- 非阻塞：`check-attr` 改用 `--all --stdin -z`，「没有列出」即未设置，不再解析字符串 `unspecified`；属性查询范围统一为
  已入库的相关文件；新增两个全局文件、属性只在索引中的用例（§6.2 ⑥）。

## rev 9 相对 rev 8 的变化

第 8 轮复审：第 7 轮的两个反例已解决；同一阻塞项剩下两处属性来源（`lh-review/codex-review-rev8-astra63.md`）。本版：
- 配置检查加入 `attr.tree`（各作用域都不能设置）；
- `.gitattributes` 与 identity 文件、`.gitignore` 一样纳入磁盘、索引、HEAD 三方核对，磁盘上有未入库的 `.gitattributes` 判不一致；
- 非阻塞：`info/exclude` 等只看有效规则（去掉空行和注释），`git init` 默认模板不再误判；`git config` 查询写明 `--list` 与作用域参数；
  `check-attr` 用 `--stdin -z` 解析，避免 `unspecified` 歧义，属性查询只覆盖已入库的相关文件；测试隔离写明要把 `HOME` /
  `XDG_CONFIG_HOME` 实际传进 Git 子进程。对应用例在 §6.2 ⑥。

## rev 8 相对 rev 7 的变化

第 7 轮复审仍是阶段 0 的同一个阻塞项（HEAD/S0 的 Git 语义一致性），给了两个新反例：入库的 `.gitignore` 在另一种大小写语义下忽略自身；
`.gitattributes` 的大小写规则只在另一种语义下生效（`lh-review/codex-review-rev7-astra63.md`）。

本版不再逐个追补属性，而是按复审建议把「Git 语义一致」整体改写为四条（§4.2 前提 4）：
1. **配置来源受限**：检查 system、global、local、worktree 各作用域，`core.autocrlf` 只能未设置或为 `false`，`core.eol`、
   `core.excludesFile`、`core.attributesFile`、`init.templateDir`、`include.*`、`includeIf.*` 都不能有，XDG 默认的 ignore /
   attributes 文件与调用方的 `info/exclude`、`info/attributes` 都为空（linked worktree 按公共 git 目录定位）；
2. **大小写两种语义都算**：对全部相关路径（含已入库的 identity、`.gitignore`、`.gitattributes`）在两种 `core.ignoreCase` 下
   分别跑 `check-ignore` 和 `check-attr`，结论必须相同；
3. **无转换**：六个转换属性在两种语义下都是 `unspecified`；
4. **入库可达**：已入库的相关文件在两种语义下都会被普通 `git add -A` 收录，或在调用方的强制加入集合中。

本机 Git 2.54.0 已验证 `check-attr` 同样受 `-c core.ignoreCase` 影响。测试按条件拆分，并隔离测试机器的用户配置（§6.2 ⑥）。

## rev 7 相对 rev 6 的变化

第 6 轮复审：阶段 1 的两个阻塞项已解决，只剩阶段 0 的 1 个阻塞项（`lh-review/codex-review-rev6-astra63.md`）。

| 复审项 | 本版处理 | 位置 |
|---|---|---|
| 阻塞 1：HEAD/S0 的 Git 语义一致性 | 新增「Git 语义一致」条件：转换属性加入 `crlf`、`ident`，并要求 `core.autocrlf` 未设置或为 `false`、无 `.git/info/attributes` 和 `core.attributesFile`；所有 `check-ignore` 查询在 `core.ignoreCase` 为 true / false 下各跑一次，结论不同即不一致；非空 `core.excludesFile` 判不一致 | §4.2 前提 4 |
| 非阻塞：超限分类 | 一致性扫描超限也归为 `resource` | §4.2 前提 4 |
| 非阻塞：pnpm `.bin` 位置 | P2 注明 pnpm 的消费位置与 npm 不同，C2 逐条记录 | §3.3 P2 第 3 条 |

## rev 6 相对 rev 5 的变化

第 5 轮复审仍为 Request changes，阻塞项 3 个（阶段 0 一个、阶段 1 两个），见 `lh-review/codex-review-rev5-astra63.md`。

| 复审阻塞项 | 本版处理 | 位置 |
|---|---|---|
| 1 一致性证明漏了普通 `git add -A` | 依赖根下磁盘上的全部文件（含不会材料化的私有文件名）都按入库规则批量判断是否被忽略；不运行 clean 过滤器，有转换属性直接判不一致；子目录工作区直接判不一致 | §4.2 前提 4 |
| 2 P1 必需边 | peer 的 optional 标记纳入源码与 lock 一致性；落到 workspace link 的边用目标 `package.json` 的 version 判断范围 | §3.3 P1 |
| 3 `.bin` 实际可执行 | 提供者的每个 bin 键都要有 `.bin` 条目；复制后逐项核对解析结果、文件类型和可执行权限 | §3.3 P2 第 3 条 |

对应测试用例加在 §6.2 ⑥ 末尾。

## rev 5 相对 rev 4 的变化

第 4 轮复审仍为 Request changes，阻塞项 7 个（阶段 0 三个、阶段 1 四个），见 `lh-review/codex-review-rev4-astra63.md`。

| 复审阻塞项 | 本版处理 | 位置 |
|---|---|---|
| 1 legacy `--verify` 被路由后丢失 | 任何显式 `--verify` 都不路由 | §4.2 前提 2、决策表 |
| 2 调用方索引与适用域 | 一致性证明纳入调用方完整索引（依赖根下不能有索引条目），支持子目录工作区、按 Git 属性比较；`install_drift` 等只在 npm workspace 域判定，独立多根只做通用安全检查 | §4.2 前提 4、5 |
| 3 普通分支预算与断管 | 主截止取模型截止与「硬截止 − 35 秒」中较早者；断管从完整解码的用例中移出 | §4.3 第 4 条，§6.2 ④ |
| 4 P1 必需落点 | 落点版本必须满足边声明的范围（范围校验器提前到阶段 1）；声明与 lock 源码条目必须一致；三方按位置核对；link 无 version、源码条目可省 name | §3.3 P1 |
| 5 `.bin` 错误版本 | 提供者由位置唯一确定（`.bin` 所在 `node_modules` 的直接子包），readlink 必须逐字等于预期；pnpm shim 同理 | §3.3 P2 |
| 6 P5 与 supplied 共享 | 每条命令后先观察记录、不恢复；连续 supplied 不恢复；derived 前后恢复并确认；目录身份只看 inode 和 mode | §3.3 P5 |
| 7 P6 复制后的规则 | 先复制、后在真实目录上按候选规则批量复查；包内 `.gitignore` 的规则来源不合法；失败按 C1 状态处理 | §3.3 P6 |

非阻塞项也顺带处理了：D 去掉 v6 遗留文字；旧布局缺 `edges` 时初始根按保守策略处理；eicrud 的验收结果写成两种可能；
新增对应的测试用例（§6.2 ⑥ 末尾）。`.bin` 的双版本例子（`rimraf` 3.0.2 与 2.7.1）已在仓库 `package-lock.json` 中核实。

## rev 4 相对 rev 3 的变化

rev 3 第三轮复审仍为 Request changes，阻塞项 8 个（阶段 0、1 各 4 个），其余为非阻塞（`lh-review/codex-review-rev3-astra63.md`）。

| 复审阻塞项 | 本版处理 | 位置 |
|---|---|---|
| 1 C1 与 supplied 检查 | 拒绝作用于整个检查集合（含 supplied）；新增 `unsealed`；写明阶段 0 的 v1 校验边界；wire 字段新增 `state` | §3.5 C1 |
| 2 参数校验与执行约束 | 预检执行完整的 `BenchmarkArguments` / `BenchConfig` 校验（拆出无副作用部分）；bounded 与显式 `--work-id` 不路由 | §4.2 前提 1–2 |
| 3 HEAD/S0 一致性与优先级 | 用文件系统遍历加 blob 比较代替 `git status`，规则来源必须是入库未改的 `.gitignore`；跑完全部检查后按固定优先级汇总 | §4.2 前提 4–5 |
| 4 外层生命周期 | 输出中断按现有协议处理；启动失败字段放进 `RuntimeErrorInfo.details`；只创建一次 `DeadlineBudget` 并保留调用方起点；清理预留 35 秒 | §4.3 |
| 5 P1 完整性 | 布局由 lock 的安装位置决定；按「实际存在的来源包」做必需 / 可选边的闭包核对；补字段要求 | §3.3 P1 |
| 6 P2 / C2 与兼容 | 旧布局只对 lock 声明的链接执行新契约；manifest 记录 `edges`、`bundled`；`.bin` 只接受两种可核对形式；新布局拒绝遮蔽文件 | §3.3 P2、P3，§3.4，§3.5 C2 |
| 7 P5 初始根 | 封存后记录所有外层根的初始状态；每条检查后删除初始根和新根中未跟踪且被忽略的新增条目，再比对；启动前和最后一条检查后也检查 | §3.3 P5 |
| 8 P6 内容覆盖 | 对全部材料化路径批量查询，以「匹配规则是否为取反」判断；验证交接按候选规则再查 | §3.3 P6 |

另外：纠正了复审第四节指出的事实（manifest 上限的行号、`event_type`、kea 三处 `resolve` 的来源、ink-grid 的 lock 范围、探针计数口径、
测试行号、unhosted 的有意变化）；补存 optique 的 lock 证据（`optique-lock-links-20261212.out`，pnpm@10.26.1、lockfile v9、20 个 `link:`）；
D 限定支持 pnpm 10.x / lockfile v9 / isolated；验收资格在 residue 截断前计算并排除零测试；阶段 2 证明通道列出待补细节。

## rev 3 相对 rev 2 的变化

rev 2 经 `gpt-6.3-astra` 复审，结论仍为 Request changes：上轮 16 项中 6 项已解决、10 项部分解决；
新提 9 项 blocking（R1–R9）、6 项 should-fix（F1–F6）、3 项 nit。评审全文：`lh-review/codex-review-rev2-astra63.md`；
rev 2 原文：`lh-review/dependency-layouts-design.rev2.md`。本版的改动：

| 评审项 | 本版处理 | 位置 |
|---|---|---|
| R1 交接完整性 | 新增「交接契约」：摘要由 controller 持有并绑定所有消费方，包装进程只读一次，部分复制和清理失败的状态逐一定义 | §2.3 G2/G3、§3.5 C1 |
| R2 预检资格 | 新增无副作用的 LH 参数校验，路由决策表唯一化，hosted 前提、相关文件与 HEAD 不一致时保持 LH | §4.2 |
| R3 执行生命周期 | 外层在第一条事件前绑定 request ID，统一预算起点，普通执行的清理也计入预算 | §4.3 |
| R4 传递依赖 | P1 改为从入库 lock 推出完整的预期解析关系（含传递依赖），再核对安装 | §3.3 P1 |
| R5 数据契约 | 捕获时生成规范化的「预期条目表」写进 manifest；writer、验证、guard 只用标准库核对它 | §3.5 C2 |
| R6 新根误删 | P5 区分三类根，只清理检查运行中新长出的根 | §3.3 P5 |
| R7 ignore 返回码 | 是否被忽略用 `-q` 的返回码判断，规则来源用 `-v` 单独取，并识别取反规则 | §3.3 P6 |
| R8 可信镜像 | 规则 A 只在 harness 提供绑定任务、镜像摘要和依赖树摘要的资格证明时启用 | §3.3 规则 A |
| R9 A′ 与 katex | A′ 明确放宽 `packageManager` 为 `yarn@*` | §3.3 规则 A′ |
| F1 探针缺口 | 逐条列出，§3.2 的「能接住」收缩为「候选」 | §3.2 |
| F2 semver | 可信校验器用 Python 实现固定的范围语法 | §3.3 规则 A |
| F3 旧布局兼容 | 新增适用范围矩阵 | §3.4 |
| F4 观测数据 | 预检状态与捕获状态分开记录，定义 empty、disabled、启动失败的观测值 | §4.3 |
| F5 测试迁移 | 列出阶段 0 就会受影响的旧断言，反例按五类写预期 | §6 |
| F6 验收资格 | 定义哪些检查结果可以作为验收证据 | §8 |
| nit | 类型名、条件字段、G1–G7、证据目录、`SOURCE.json` 剩余偏差改为动态计算 | 各处 |

另外补存了两项此前跑过但未存档的证据：meriyah 的同一棵树比较、delegation 的 `which` 版本
（`lh-evidence/ds10-misc/sametree-and-which-20261212.out`，见 §0）。

## rev 2 相对 rev 1 的变化

rev 1 经 Codex（`gpt-6.3-astra`）只读评审，结论为 Request changes（6 blocking / 7 should-fix / 3 nit）。
评审全文：`lh-review/codex-review-astra63.md`；rev 1 原文：`lh-review/dependency-layouts-design.rev1.md`
（均在 `/Volumes/Mac_Ext/link_cache/codes/` 下）。本版的主要改动：

1. **不再声称「不削弱任何保证」。** §1 按代码重新界定 T1–T7 现有的实际强度，§2.3 单列现有实现缺口（G1–G7）。
2. **B、D 增加依赖解析完整性和 workspace 链接的统一校验**，writer、验证交接、guard 复原三处用同一套约束。
3. **A 改为有条件的 `installed-record` 支持**，写明它改变了 T4 的信任基础，以及成立所需的镜像前提。
   A' 默认关闭，单独评审。
4. **删除运行中回退。** 第一阶段只做预检路由和可观测性；运行中回退另立设计，§4.4 列出前置条件。
5. **`lh.routed` 改由单一外层入口拥有 writer**，遵守 JSONL 协议（单一 request、sequence 连续、恰好一个 result）。
6. **用修正后的探针 `p93b.py` 补齐原始数字**：双向比对覆盖所有深度和 scoped 包，并核对 workspace 链接、
   optique 根 store 的完整目录列表、声明范围的 semver 校验。rev 1 中无原始输出支撑的数字已替换。
7. 更正提交归属（`_DependencyGuard` 来自 `3f7068c3f`）、行号，以及 eicrud 被拒的真实原因（见 §3.2）。

## 0. 改哪个仓库、证据放在哪

**修复落在 jiuwenswarm，不在 long-horizon-controller。**

- `jiuwenswarm/lh/SOURCE.json` 中 `dependency_environment.py` 一项只有 `sha256`，没有 `source` 字段。
  该文件由 jiuwenswarm 的 `4713ed025` 新建。
- `check_prerequisites.py` 的 `source_sha256=d58ac2f8…` 等于 controller main（`228152642`）上
  `src/long_horizon/check_prerequisites.py` 的哈希。controller 版本里没有任何 `node_modules` 或 lock 逻辑。
  依赖交接、guard、缺工具归因都是 jiuwenswarm 后加的。
- #93 在 controller 里只起跟踪作用，PR 用评论关联即可。
- **`SOURCE.json` 有 13 个文件的哈希已过期**（111 个里复算，2026-12-12）。其中 `dependency_environment.py` 和
  `run_json.py` 都是 `2e47cb5f6` 改了却没同步。本次更新所有被修改文件的哈希；实施完成后按最终修改集合
  重新计算剩余的历史偏差（若 `controller.py`、`candidate_artifacts.py`、`partial_review_feedback.py`、
  `verification_diagnosis.py` 也被修改，剩余应为 7 项），另开 issue 记录
  （`tests/lh/test_pact_core_sources.py` 不检查 `files` 映射）。

**证据（持久位置 `/Volumes/Mac_Ext/link_cache/codes/lh-evidence/`，即原 `~/Public/codes/lh-evidence`）：**

| 路径 | 内容 |
|---|---|
| `ds10-integ6/<trial>/jiuwenswarm-lh/run-*/` | delegation ×2、kea ×2 的 `selection.json`、7 份基线 `check-results.json`、各检查 stdout/stderr |
| `ali-integ6/{meriyah,koota}-*/` | ali-server `runs/integ6` 的 harbor 产物和从 `lh-run-dir.tgz` 解出的 JSON，含 meriyah 的 2 份基线 |
| `ds10-misc/probe93-20261212.out` | rev 1 的探针输出（`layout93.sh`、`proto93.py`） |
| `ds10-misc/p93b.out` | rev 2 的探针输出（`p93b.py` + `sem93.js` + `run93b.sh`）；`--network none`，`/app` 以外的挂载只读（容器本身没设只读，且执行了 `git config --global`） |
| `ds10-misc/sametree-and-which-20261212.out` | meriyah 任务镜像与 12 个 verifier 镜像的依赖 manifest 集合哈希（带完整镜像 ID）；delegation backend 顶层 `which` 等 4 个包的 lock 与安装版本 |
| `ds10-misc/nmscan2.out` | 113 题的依赖布局粗扫（只数目录和根 metadata，不能当作路由基线） |

探针镜像：任务目录 `~/lh-gate-run/tasks/<t>/task.toml` 中有 `docker_image` 时用任务镜像（meriyah、delegation），
否则取本机第一个匹配的 `<task 前 32 字符>__*__verifier__trial-main` 镜像；同一题两次探针可能用了不同的 verifier 镜像
（例如 eicrud 的 `aiyhrin` 与 `suytn2d`、optique 的两个标签）。阶段 1、2 的镜像验证改为固定完整镜像摘要。

**meriyah 同一棵树：** 任务镜像（`sha256:43ce6184…`）和本机全部 12 个 verifier 镜像，依赖 `package.json`
集合哈希都是 `8fcb069687cd6b4e…`。这只证明各包的 manifest 相同，不能证明运行器代码、可执行权限和链接目标相同；
阶段 2 改用完整依赖树摘要（与 capture manifest 同口径）重新比较，meriyah 不豁免。

---

## 1. LH 为什么要做依赖隔离

### 1.1 七类威胁，以及现有实现的实际强度

| 威胁 | 现有机制 | 实际强度与已知局限 |
|---|---|---|
| T1 候选篡改依赖或借依赖作弊 | 依赖移出 arena，Core 看不到（`dependency_environment.py:892-893`）；私有输入只读（`:692-707`）；每个 writer 拿一份副本，调用后删除（`DependencySession`，`:1059-1147`）；验证侧逐文件核对 sha256（`check_prerequisites.py:318-333`） | **有限。** `_seal_input` 忽略 chmod 失败，`manifest.json` 未设只读（G1）。依赖 manifest 没有从捕获到验证入口的独立摘要绑定（G2）。检查改了依赖文件后自身**通过**的，通过结果保留，只记 `dependency_residue`（`check_prerequisites.py:1483-1498` 只处理失败行；README 也这样写） |
| T2 依赖进入候选提交 | 每个根必须被 ignore（捕获侧 `_assert_ignored`，`:357-376`；验证侧 `check_prerequisites.py:388`）；根下不能有入库文件（`:402-406`、`:486-487`） | **成立，但两侧判据不一致。** 捕获侧对 `relative` 不带尾斜杠查，验证侧带尾斜杠查。`**/node_modules/**` 这类规则只命中带斜杠的形式（eicrud 实测，§3.2）。另外，`check-ignore --no-index` 也会命中 `info/exclude` 和全局 excludes，不只是入库规则 |
| T3 检查之间互相污染 | `_DependencyGuard` 在派生检查之间比对 lstat，从捕获重新复制（`check_prerequisites.py:477-663`）；复原失败则后续检查不运行，记 `dependency_integrity` | **有缺口。** guard 初始化失败时只记 `watched=False`，检查照样运行（`:1256-1263`，拒绝只在 `guard is not None` 时，`:1333-1346`）（G3）。guard 只监控捕获清单内的条目；检查运行中新长出的 `node_modules` 不在监控内，`_put_back` 也会保留被忽略的文件（`:243-265`）（G4） |
| T4 依赖是项目锁定的版本 | npm：安装记录逐包对照入库 lock（`:499-510`）；pnpm：已装 lock 与入库 lock 字节一致（`:426-427`）；候选改了 manifest 或 lock 就不交接（identity，`:514-556`；`check_prerequisites.py:374`） | **只核对存在的东西。** npm 只比较安装记录里有的条目，字段双方都有时才比较；不要求 `link` 类型一致，也不反向检查 lock 里有、磁盘上没有的包（G5） |
| T5 开发者工作区被改 | 只动一次性 arena；全部通过才移动（`:826-828`）；回滚失败抛 `DependencyIntegrityError`（`:559-609`）；描述符锚定删除（`:936-1509`） | 成立。运行中回退会引入新的工作区写入风险，所以本版删除了它（§4） |
| T6 泄露凭据 | 按文件名排除 `.npmrc`、`.env` 等（`:68-85`、`:637`） | 成立。新增规则会读取更多包的 `package.json`，读取前必须检查路径、文件类型和大小，不能跟随链接 |
| T7 歧义导致部分可见 | 有其他 lock 或标记就整组拒绝（`:410-421`、`:488-493`）；docstring 写明担心子 importer 经祖先目录解析到半套依赖（`:18-21`） | **没有解析完整性校验。** `_scan_roots` 只发现实际存在的根（`:281-319`）；pnpm 只检查每个根是 importer，不反向检查每个 importer 是否装全（`:379-444`）（G6） |

### 1.2 每条限制是哪次提交加的、为了什么

`dependency_environment.py` 共 3 次提交（`git log --follow`）；`check_prerequisites.py` 中与依赖有关的提交见下表（`git log -S`）。

| 限制或机制 | 引入 | 动机 |
|---|---|---|
| 移出 arena、私有输入只读、每个 writer 一份副本、描述符锚定清理、`_PRIVATE_NAMES`、identity | `4713ed025`（12-04） | P0/P1 的 writer 需要离线的 pnpm 工具，但被忽略的依赖树不能进入 Core（T1、T5、T6）。提交说明为空，理由见同一提交的 README「Hosted pnpm 依赖物化」 |
| 依赖根必须被 ignore | `4713ed025`；`8d98ef7cd` 在验证侧加了带尾斜杠的检查 | T2 |
| 有其他包管理器的 lock 就拒绝 | `4713ed025`；`8d98ef7cd` 扩展到 npm | T7 |
| **只认根目录的 `node_modules`**（npm） | `8d98ef7cd`（12-05） | 第一版 npm 支持只覆盖最简单的布局。提交说明没有给出任何安全理由，属于范围收缩 |
| **lock 必须入库** | `4713ed025`（pnpm importers）、`8d98ef7cd`（npm） | T4 的版本来源；identity 用 lock 的 blob 判断候选有没有改依赖声明 |
| `.package-lock.json` 逐包核对、manifest 写入前检查 16 MiB 上限、验证 checkout 交接 `_hand_over` | `8d98ef7cd` | T4；检查拿不到项目工具时会被误判为候选缺陷 |
| `_DependencyGuard`、`dependency_residue`、`dependency_integrity` | **`3f7068c3f`**（12-05，*decide one verification row the same way in every stage*） | T3（rev 1 误写为 `8d98ef7cd`） |
| 按路径启动的依赖文件也算 `project_tool` | `5d4f01840` | 缺依赖的失败不能当作候选缺陷 |
| 经 shell 给出目录（`"$PWD/..."`）的路径归因 | `7f40d13a0`（12-06） | 同上 |
| 区分安装放置的文件与运行器缓存 | `17f4f1609`（12-06） | 测试运行器改写自己的缓存，不应让真实断言失败被当成环境问题 |
| 启动前预检路由 | `2e47cb5f6`（12-12） | 不支持的布局让所有检查都判不出（§3.1），先改走普通模式止损 |

**结论：** 「只认根 `node_modules`」和「lock 必须入库」主要与 T4 和 T7 有关。放宽它们需要两个前提：
一是为新布局找到同样能被核对的版本来源（T4），二是补上解析完整性校验（T7）。rev 1 只考虑了前者。
多根布局也会扩大 T3 的污染面（更多根、更多链接），所以还需要 P5 的新根约束和 §3.5 的交接契约。

---

## 2. 现在的实现：数据流

### 2.1 主流程

```
调用方 workspace ──(process_cli/main.py:339-353)──► lh_unsupported_reason (run_json.py:488-525)
   │   └─ unsupported_dependency_layout (dependency_environment.py:710-781)：只读预检，读调用方 HEAD，上限 60 s
   │        ├─ 返回原因 → main.py:351 写 stderr，:352 execute_source(run_json)（★ 只有 stderr 能看到）
   │        └─ None     → execute_lh_run_json
   ▼
run_lh_document (run_json.py:528-)
   预算从 :533 开始计；prepare_arena (:381-) 复制工作区、git add -A，生成新的 S0（不是调用方 HEAD）
   _capture_hosted_dependencies (run_json.py:449-485)
      门槛：workflow=suite ∧ hosted_run_json ∧ 没有 --no-dependency-materialization ∧ 支持描述符清理
      └─ capture_dependency_input (dependency_environment.py:784-933)
           _scan_roots：找出所有外层 node_modules，不跟随链接                    (:281-319)
           lock 选择 / packageManager 校验                                      (:836-864)
              lock 未入库 → skipped「root package.json and a supported lock file are not tracked」
           _identity_for_head：所有 manifest、workspace 配置、lock 的 blob id     (:514-556)
           pnpm → _validate_roots (:379-444)；npm → _validate_npm_roots (:461-511)
              多个 npm 根 → rejected「npm dependency roots other than the root node_modules…」
           _move_roots → _scan_manifest（每个条目记 path/kind/mode/size/sha256）→ 写 manifest.json → _seal_input
           任何异常 → _restore_roots 放回；放不回 → DependencyIntegrityError（在 lh.enabled 之前抛出）
      capture_dependency_input 对无根返回 status=empty 的记录，:485 再把 empty 转成 None；
      成功时记录为 {schema, status, reason, input_dir, roots, identity, layout}（layout 只在成功路径加入）
   cli.py:213-220 把 dependency_capture 传进 BenchmarkArguments（字段在 controller.py:382）
   │
   ├─► Writer（P0、P1、反馈阶段）：dependency_scope_for → DependencySession (:1512-1541)
   │     调用点：suite.py:817、:1495；controller.py:3500；partial_review_feedback.py:2405
   │     __enter__：identity 一致 → 按清单复制并核对 sha256 → _validate_links (:1360-1391)
   │     __exit__：描述符锚定删除；确认不了 → DependencyIntegrityError
   │     report() (:1149-1152)：未启用时返回 None；否则 {schema, role, status, reason, roots}，
   │       status 取 materialized（调用期间）、clean、skipped、rejected、dirty
   │       P0 的报告写进 selection.json 的 long_horizon.p0.dependency_environment
   │
   └─► 公开验证：verification_dependency_input(args) (:1544-1562)，只在 status=ready 时给出目录路径
         controller.py:761 → harbor_unified/candidate_artifacts.py:294 observed_command(...)
         → 单独启动的 `python -I` 包装进程中运行 check_prerequisites.run_observed (:1218-；:54-55、:1527-)
             _hand_over (:349-423)：identity 一致、目标空闲、带尾斜杠被候选的 ignore 规则覆盖、核对 sha256；
                链接只检查有没有跑出 checkout (:405-412)，不调用 writer 侧的 _validate_links
             _DependencyGuard (:477-663)：每条派生检查前后比对 lstat，变化的从捕获重新复制，新增的删除
             失败行点名的工具缺失 → dependency_prerequisite{kind: project_tool}
             只有存在 handoff 且 source=derived 的行写 dependency_handoff (:1400-1413)
         → method_routing.recorded_environment (method_routing.py:18) 是主要的判定入口，读它的有
            反馈阶段、P1 路由 method_diagnosis (:39/:90)、regression_handoff (:109)；
            verification_diagnosis.py:1064-1065、:1094-1103 则直接读该标记，判为「框架未启动」，不再解析测试报告
```

### 2.2 skip 与 reject

- **skip**：这种布局拿不到，但没有危险（lock 未入库、`packageManager` 不匹配、截止时间到、Git 查询失败）。
- **reject**：有歧义或不安全，整组都不给（多个 npm 根、根没被 ignore、有其他 lock 或标记、版本不一致）。
- 两者都不修改 arena。
- **预检的「保持 `--lh`」只覆盖部分情况。** `:773-778` 靠 `_Skip` 原因字符串里有没有 `bound`、`deadline`、
  `inspection failed` 来判断。但扫描条目超限（`:302-303`）、入库文件超读取上限（`:222-226`）、安装记录超限
  （`:497-498`）抛的都是 `_Reject`，会被路由；`check-ignore` 的其他 Git 错误会被当成「未 ignore」（`:364-376`）；
  依赖文件总字节上限（`:657-658`）和紧凑 manifest 的字节上限（`:911-914`）都发生在预检之后，预检根本看不到。
- **预检和正式捕获看到的树可能不同。** 预检读调用方 HEAD，捕获读 arena 的 S0。未提交的 manifest 改动、
  没被 ignore 的未跟踪 lock，都可能让两边结论不一致。

**谁读 capture 记录：** `DependencySession` 和 `verification_dependency_input` 只认 `status == "ready"`。
P0 的报告写进 `selection.json`。`lh.finished` **不包含** capture 状态：其固定字段是 `long_horizon`、`outcome`、
`applied_files`、`verified_workspace_tree`、`apply_error`、`elapsed_seconds`，以及 `_event` 加入的 `event_type`（`run_json.py:419-429`）；时钟字段只在有宿主上限时加入
（`run_json.py:654-656`），`publication`、`public_review`、`partial_review_feedback` 等按条件出现（`:646-691`）。
有些启动错误发生在 `lh.enabled` 之前（`:570-590`），这时只有终止 result，没有 `lh.finished`。
`partial_review_feedback.py:1582-1585` 只投影 handoff 的 `status`、`reason`、`roots`。

### 2.3 现有实现的缺口（与新布局无关，但新布局会扩大影响）

| 编号 | 缺口 | 位置 | 处理 |
|---|---|---|---|
| G1 | `_seal_input` 忽略 chmod 失败，`manifest.json` 未设只读；面对能运行任意项目代码的候选，权限位不是硬边界 | `dependency_environment.py:692-707` | 阶段 0：manifest 也设只读，chmod 失败记入 capture 记录；文档写明真正的边界是进程身份和文件系统，不是权限位 |
| G2 | 依赖 manifest 没有独立摘要绑定；验证入口拿到的只是目录路径；writer 自己重读 manifest（`:1168-1180、:1204-1220`），baseline 从磁盘重算摘要（`baseline_check.py:104-139`） | `:1544-1562`；`check_prerequisites.py:291-315、:1247-1253` | 阶段 0：§3.5 C1，摘要由 controller 持有，writer、验证、guard、baseline 绑定同一个值 |
| G3 | guard 初始化失败时仍然运行派生检查（`materialized`、`watched=False`）。另有两条路径：第一次读 manifest 失败后 `_hand_over` 自己再读一次（`:367-371`），复制成功也不会建 guard，连 `watched` 字段都没有；部分复制后清理用 `ignore_errors=True`（`:336-346`），失败也只返回普通 `skipped`，checkout 里可能残留部分工具 | `check_prerequisites.py:1247-1263、:1333-1346、:419-423` | 阶段 0：§3.5 C1 的状态表；凡已复制却证明不了完整性或监控状态的，从第一条派生检查起拒绝 |
| G4 | guard 不监控捕获根之外新长出的 `node_modules`；`_put_back` 保留被忽略文件 | `:492-505、:541-566、:243-265` | 阶段 1（B/D 的前提）：P5 的三类根 |
| G5 | npm 只核对安装记录里有的条目；不比较 `link` 类型；不反向检查 lock 里有、磁盘上没有的包 | `dependency_environment.py:474-478、:501-510` | 阶段 1：P1、P3 |
| G6 | 没有解析完整性校验：缺失的依赖（含传递依赖）会向上解析到祖先目录里的另一版本 | `:281-319、:379-444` | 阶段 1：P1 从入库 lock 推出完整的预期解析关系 |
| G7 | 缺工具归因按命令全文做词元匹配；任意一个根的 `.bin` 有同名工具就算「有」；只展开根 `package.json` 的 scripts | `check_prerequisites.py:795-810、:855-861、:889-895、:921-932、:935-940` | 单独修复，作为验收边界。**实例：** kea 两次运行的 4 份基线中 6 行带 `project_tool`，全部是 `value=resolve`，对应 3 条检查（n34cPR9 #14、t6D9H9u #7、#12），**三条都执行到了真实断言**：#14 Jest `1 failed, 3 passed`、`Expected: 1 / Received: 2`；#7 `assert.notStrictEqual` 失败；#12 `expect(...).toBe('callable')` 失败。原因是命令全文中出现了词元 `resolve`：#14 是 Promise 的参数名，#7 是错误消息中的 `must resolve inside`，#12 是注释中的 `selector inputs resolve through` |

---

## 3. 让这些题用上 LH

### 3.1 现状的代价（实测）

| 运行 | capture | 检查结果 |
|---|---|---|
| delegation 4aNjRWn（integ6） | rejected（多个 npm 根） | 两份基线各 10/10 失败，没有 `dependency_handoff`；输出有 `vitest is not installed`、`npm error network`、`not found`、`Cannot find module` |
| delegation 6Ea6AtQ | rejected | 7/8 失败、1 条通过；失败中第 7 条是提交差异为空，不全是缺工具 |
| meriyah 2Uxg7Ed | skipped（lock 未入库） | 两份基线各 14/14 失败，各有 1 条记 `project_tool`；顶层 `stop_reason=public_evidence_unavailable`，partial-review 阶段的 `stop=not_repaired`；最终 verifier F2P 48/49、reward 0 |
| kea ×2（对照，根 pnpm） | P0 `clean`，roots=[node_modules] | 每行都是 `materialized`，但有 §2.3 G7 的误判 |
| koota（对照，pnpm 多包） | P0 `clean`，多个 benches/ 根 | 依赖清理正常；但 `stop_reason=timeout_before_planning_deadline`、`public_verification=null`，公开检查没跑。最终 verifier reward 1 |

### 3.2 每题的真实布局（`p93b.out`，2026-12-12）

探针用带尾斜杠的 `check-ignore -v` 查询每个根，都命中了正向规则（规则来源见原始输出）；这只说明根目录本身匹配，
不能推出 P6 要求的「全部内容都被忽略」。`node_modules` 总字节都低于 1 GiB 上限
（最大为 quill 根 677 MB；delegation 两根合计 781 MB）。

| 题 | 布局 | 关键事实（`p93b.out`） | 现在 | 本设计 |
|---|---|---|---|---|
| meriyah | 单根，只入库 `package.json` | `package-lock.json` 在磁盘上但被 ignore；安装记录 541 条 ↔ 磁盘 541 个包（含所有深度和 scoped），双向 0 缺失 0 多出 0 版本差；声明 33 个全在记录中，semver 33/33 满足 | skip | A 候选 |
| ink-grid | 同上，探针查的三种 lock 文件（`package-lock.json`、`yarn.lock`、`npm-shrinkwrap.json`）都不在磁盘上 | 757 ↔ 757，0/0/0；声明 54 个（另 3 个 peer），semver 54/54 | skip | A 候选 |
| testem-bail | 同上 | 680 ↔ 680，0/0/0；声明 43，semver 43/43 | skip | A 候选 |
| testem-per-launcher | 同上 | 674 ↔ 674，0/0/0；声明 43，semver 43/43 | skip | A 候选 |
| katex | 单根，入库 `package.json` + `yarn.lock`，`packageManager: yarn@4.1.1` | 有 `.package-lock.json` v3，没有 yarn/pnpm 标记（只是「由 npm 装出」的线索）；1666 ↔ 1666，0/0/0；semver 77/77 | skip（还没走到「其他 lock」的 reject 分支） | A' 候选（默认关） |
| sql-formatter | 单根，入库 `package.json` + `yarn.lock`，无 `packageManager` | 同上；970 ↔ 970，0/0/0；semver 36/36 | skip | A' 候选（默认关） |
| happy-dom ×2 | npm workspaces：根 + 3 个子根 | 入库 `package-lock.json`；根记录 947 条（4 个 link），943 个非 link 条目（含子根下的）在磁盘上全部存在、0 版本差；根 `node_modules` 下磁盘上 916 个包全部在记录中；有子根的 3 个 workspace 的 `node_modules/<name>` 都是指向 `P` 的符号链接，且 lock 中 `link: true`、`resolved=P`（第 4 个 link 未逐一核对）；直接声明依赖按「先子根、再根」核对，探针计数为 33/32、11/9、11/11（声明数/计入 ok 数，差值是 link；探针在 lock 条目或 version 缺失时也可能计入 ok）；lock 列在子根下的直接条目在磁盘上 0 缺失 | reject | B 候选 |
| quill | npm workspaces：根 + `packages/quill` | 根记录 1442 条（2 个 link），0/0/0；`node_modules/quill → ../packages/quill`，lock `link: true`（另一个 link 未逐一核对）；49 个直接声明依赖探针计数 49/49 ok（同样的计数口径）；子根直接条目 0 缺失 | reject | B 候选 |
| optique | pnpm workspace，**根目录没有入库 `package.json`** | 入库 `pnpm-lock.yaml`、`pnpm-workspace.yaml`；lock 没有根 importer `.`；根 `node_modules` 完整列表只有 `.modules.yaml`、`.pnpm`、`.pnpm-workspace-state-v1.json`（`p93b.out`）；已装 lock 与入库 lock 字节一致、11 个子根正好是 11 个 importer（来自 rev 1 探针 `probe93-20261212.out`，用的是另一个 verifier 镜像）；每个 importer 的直接声明依赖都有路径，无悬空 | skip（issue 误分为「lock 未入库」） | D 候选 |
| eicrud | npm workspaces：根 + `cli/`、`core/`、`shared/` | **当前代码因「有多个根」先被拒**（`dependency_environment.py:480-481`）。放开多根后，安装偏离入库 lock 仍足以拒绝：`cli` 有 3 个、`shared` 有 1 个直接依赖装的版本不是 lock 指定的（`@types/node` 锁 24.3.0、装 24.13.2；`js-yaml` 4.1.0→4.2.0；`lodash` 4.17.21→4.18.1，`p93b.out`）；根记录里有 lock 没有的 `@unrs/resolver-binding-linux-x64-gnu`（rev 1 探针）；`cli`、`shared` 各有自己的安装记录，子目录还有磁盘 lock。ignore：规则 `**/node_modules/**` 只对带尾斜杠的查询命中 | reject | 继续路由 |
| delegation | 两个独立 npm 根，根目录没有 | 各自入库 lock（v3），没有安装记录。backend：lock 421 条（76 个 optional 未装）、磁盘 346 个包，9 缺失、4 版本差（顶层 `which` 锁 2.0.2、装 4.0.0，`isexe`、`picomatch`、`signal-exit` 同样不一致，见 `sametree-and-which-20261212.out`）、10 个多出；frontend：lock 374 条（80 个 optional 未装），38 缺失、**126 版本差**（如 `@babel/code-frame` 锁 7.27.1、装 7.29.7）、10 个多出 | reject | 继续路由 |

说明：
- 「候选」表示布局有被该规则接住的潜力；要等实现后在固定镜像上通过完整资格检查，才算「接住」。
- 数字口径：`present` 是磁盘上存在的非 link 记录条目；`missing` 不含标记为 optional 的条目；
  `disk_not_in_record` 在 A 模式遍历根下所有深度，在 B 模式只遍历根 `node_modules`。
- semver 用项目自己安装的 `semver` 包（`sem93.js`，`includePrerelease: true`）判断，只覆盖 `dependencies` 和
  `devDependencies`；它只是探针，可信校验器的语法见 §3.3 规则 A。

**`p93b.py` 的已知缺口**（因此上表只能说明「有潜力」，不能说明已满足 §3.3 的完整规则）：

| 探针位置 | 缺口 | 被削弱的结论 |
|---|---|---|
| `p93b.py:6-19` | 不检查 Git 和 find 的失败；根发现限深 5、只找真实目录、按空白拆路径 | 根集合是否完整；链接形式的异常根 |
| `p93b.py:16、:94-96、:111-120` | 用 index 和磁盘 manifest，没统一用 HEAD；入库 metadata 只列根层；磁盘 lock 只查三种 | A 的「HEAD 中没有任何 lock」等条件 |
| `p93b.py:21-46` | 部分目录读取错误被当成空集；嵌套 `node_modules` 自身是链接时可能被跟随 | 反向检查可能漏项 |
| `p93b.py:56-79` | 非 link 条目可能经符号链接读到 `package.json`；不查包名和类型；`devOptional and False` 永远不生效 | P2、P3 的类型一致性和 optional 语义 |
| `p93b.py:80-85` | B 模式只在根目录做反向遍历 | 子根里多出来的包（happy-dom、quill） |
| `p93b.py:122-139` | 只对有子根的 workspace 核对链接 | 全部 workspace 链接 |
| `p93b.py:141-160` | 只查直接依赖；跳过根项目、optional、link 和中间祖先；lock 条目缺失或无 version 时也可能计为 ok；lock 要求放在根、磁盘却在子根提供同版本时也算 ok | P1（尤其是传递依赖） |
| `p93b.py:162-167` | 只数已发现子根中的直接、非 optional 缺失位置 | 更深层和整个缺失的子根 |
| `p93b.py:168-181` | 用正则识别根 importer；`lexists` 接受普通文件；只对已有链接查悬空 | D 的 importer 集合、链接类型和版本 |
| `run93b.sh:7-12` | 取第一个匹配的 `latest` 镜像；只记截短的镜像 ID；Python 或 semver 子步骤失败会被后面 `echo` 的成功掩盖 | 可复现性 |

阶段 1、2 的镜像验证不再用探针，改为直接运行实现后的捕获代码，记录完整镜像摘要和每一步的退出状态（§6.4）。

### 3.3 规则

**公共前提（适用范围见 §3.4 矩阵；阶段 1 实现）：**

- **P1 解析完整性（补 G5、G6，回应 R4 与 rev 3 复审 5）。** 不从「实际装了什么」出发，而是**从入库 lock 推出预期解析关系**，
  再核对安装结果。
  - **布局由 lock 决定，不由发现的根决定。** npm lock 中只要有任何非 optional 的位置落在 `<P>/node_modules/…`（P 是 workspace），
    就走规则 B 的严格路径，即使磁盘上这些子根整个不存在（那时 P1 会因预期位置缺失而 reject）。只有 lock 的所有安装位置都在根
    `node_modules/…` 下时，才可能走旧单根路径。D 遍历 lock 中**全部** importer，不由发现的根反推。
  - **预期表与边。** npm 的预期表 = lock 的 `packages`（位置 → 条目）。依赖边来自每个条目的 `dependencies`、
    `optionalDependencies`、`peerDependencies`（`peerDependenciesMeta.<n>.optional` 标记可选 peer），根项目和 workspace 源码条目
    （key 为 `""` 和 `<P>`）另加 `devDependencies`。每条边的落点 = 按 Node 查找顺序（来源位置的 `node_modules` → 各级祖先 → 根）
    在**预期表内**找到的第一个同名位置。
  - **闭包核对。** 从根项目和全部 workspace 出发，只沿「来源包实际存在」的边走：
    - 必需边（dependencies、dev、非 optional peer）：落点必须存在于预期表；预期表里找不到落点 → reject；落点在磁盘上必须存在、版本相同；
      **落点版本还必须满足这条边声明的范围**（回应 rev 4 复审 4：否则「workspace 要 `x@2.0.0`、自己的子根缺了、根上有 `x@1`」
      会得到一条自洽但错误的边）。范围用规则 A 的 Python 校验器判断（该校验器提前到阶段 1 实现，A 和 B 共用）；
      不支持的范围语法 → reject。
    - 可选边（optionalDependencies、optional peer）：落点可以不在磁盘上，但此时沿查找顺序也不能找到任何同名的其他安装（不能被顶替）。
    - 平台条件（`os`/`cpu`/`libc` 与当前平台不符）只豁免「仅经可选边到达」的落点；一个已安装的父包经必需边需要的包，不能因平台被豁免。
    - lock 条目上的 `optional`/`devOptional` 标记只作参考，判断以边为准。
    - bundled（`inBundle: true`）：不要求独立的安装记录，但其文件必须在父包目录下实际存在，并按 C2 记录核对。
    - link 条目：链接本身按 P2 核对，link **记录**不要求 `version`。但**依赖边落到 workspace link 时仍要做范围判断**（回应 rev 5 复审 2.2）：
      用链接目标的入库 `package.json` 的 `version` 判断是否满足入边声明的范围（与 npm 相同：link 的版本取自目标，
      `@npmcli/arborist/lib/link.js`、`dep-valid.js`）；lock 源码条目 `packages[<P>]` 写了 `version` 时必须与之相同。
      不满足或无法判断 → reject。
  - **声明与 lock 源码条目一致（严格布局）。** 根项目和每个 workspace 的入库 `package.json` 中，`dependencies`、`devDependencies`、
    `optionalDependencies`、`peerDependencies` 的名字和范围，以及每个 peer 的 `peerDependenciesMeta.<n>.optional`（缺省按 `false`
    规范化，回应 rev 5 复审 2.1：否则 lock 可以把必需 peer 降成可选），必须与 lock 中对应源码条目（`packages[""]`、`packages[<P>]`）逐项相同；
    lock 漏了声明（`tests/lh/test_lh_unsupported_dependency_route.py:46-49` 的旧 fixture 就有这种差异）→ reject，不按 lock 枚举了事。
  - **字段要求。** `packages[""]` 不要求 `version`；workspace 源码条目（`<P>`）的 `name` 可以省略（npm 不保证写出），
    省略时用 `P/package.json` 的 `name`，两者都有时必须相同；`link: true` 条目不要求 `version`（npm 的 link 记录本来就没有，
    `@npmcli/arborist/lib/shrinkwrap.js`）；其余安装条目要求 `version`。缺必需字段 → reject。
  - **三方按位置核对（严格布局）。** 磁盘上每个实际存在的非 bundled 安装位置（包括已安装的 optional 包），都必须同时出现在
    安装记录（`.package-lock.json`）和 lock 中，三方 `version` 相同，类型（目录 / 链接）相同；`resolved`/`integrity` 双方都有时相同。
    optional 只豁免「合法缺失」，已经存在的安装照样核对。安装记录中的条目必须是 lock 条目的子集。
  - pnpm 的预期表来源不同，见规则 D 和 §3.5 C2。
- **P2 统一链接契约（回应 R5）。** 三类链接分别定义预期目标，全部在捕获时算好写进 manifest（§3.5 C2）：
  - workspace 链接：npm lock 中 `link: true` 条目的 `resolved` 给出目标目录；该目录必须有入库的 `package.json`，
    且 `name` 一致。验证时目标是 arena/checkout 中的源码目录，不在私有 `roots` 里，所以校验对象是「checkout 根 + 相对目标」，
    不能在移出后的私有目录上解析。
  - 依赖内部链接（pnpm 的 store 链接）：目标由 pnpm lock 推出（规则 D）；目标必须落在已捕获的根内。
  - `.bin` 条目（回应 rev 3 复审 6.3）：只接受两种形式，其余 reject：
    **提供者由位置唯一确定（回应 rev 4 复审 5）。** `<loc>/node_modules/.bin/<cmd>` 的预期提供者，是安装位置恰好为
    `<loc>/node_modules/<pkg>`（`.bin` 所在 `node_modules` 的**直接子包**）、且 `bin` 映射含键 `<cmd>` 的那个包；
    这与 npm 生成 bin 链接的方式一致（`bin-links` 用所属安装位置的 `node_modules/.bin`）。同一 `.bin` 目录有两个直接子包
    提供同名命令 → reject（歧义）；找不到提供者 → reject。预期目标由捕获侧算好写进 C2 的 `expected`。
    1. 符号链接：readlink 结果必须**逐字等于**预期提供者的 `bin` 文件的相对路径（如 `../rimraf/bin.js`）。
       指向别处同名同键的包（例如嵌套的 `node_modules/fstream/node_modules/rimraf/bin.js`，版本不同）→ reject。
    2. pnpm 生成的 shell shim（普通文件）：只接受阶段 1 支持的 pnpm 版本（以 `.modules.yaml` 的 `packageManager` 为准，
       见规则 D）所生成的固定模板。捕获侧从 shim 中解析出被执行的相对路径和附加的 `NODE_PATH`：被执行文件必须是按上面规则
       确定的提供者的 `bin` 文件（pnpm 中提供者是该 importer 的 `node_modules/<pkg>` 链接指向的 store 包），`NODE_PATH` 的每一项都在已捕获的根内；
       验证交接后在目标 checkout 中重新核对这两项。解析不了或模板不符 → reject。npm 在非 Windows 平台写的是符号链接，不接受普通文件形式。
    3. **实际可执行（回应 rev 5 复审 3）。** （以下「提供者所在 `node_modules/.bin`」是 npm 的规则；pnpm 的 `.bin` 位置不同：
       importer 直接依赖的工具在该 importer 的 `node_modules/.bin`，store 内传递依赖的工具在消费包自己的 `node_modules/.bin`，
       提供者来自该消费包的子依赖图。C2 对 pnpm 逐条记录「消费位置、提供包位置、命令名、被执行文件」，推导不了就 reject。）
       每个提供者包的 `bin` 映射中的每个键，都必须在该包所在 `node_modules/.bin` 中有对应条目
       （缺失 → reject；否则 npm script 按 `.bin` 目录从近到远加入 PATH，`@npmcli/run-script/lib/set-path.js`，会落到祖先目录里
       同名的另一个版本）。复制后逐项核对：链接实际解析到提供者包内的普通文件，且该文件对执行身份可执行（复用
       `check_prerequisites.py:898-916` `_usable_tools` 的 `isfile` + `X_OK` 逻辑，但按指定位置逐项判断）；pnpm shim 本身必须可执行，
       其中被执行的目标按模板核对存在。悬空、类型不对、不可执行 → reject（捕获时）或 `materialized_unwatched`（交接后）。
  - 三处（writer、验证交接、guard 复原）在复制完成后都调用同一个标准库函数，按 manifest 中的预期条目做全树校验。
- **P3 双向比对与遮蔽（回应 rev 3 复审 6.2）。** 预期表（P1）→ 磁盘：见 P1。磁盘 → 预期表：遍历每个根下所有深度的包目录（含 scoped），
  每个都必须是预期表中的位置。双方 `link` 类型必须一致。**新布局采用保守策略**：任何 `node_modules` 目录（含 scope 目录）的直接子项
  只能是预期包目录、scope 目录、`.bin`，或白名单中的元数据（`.package-lock.json`、`.modules.yaml`、`.pnpm`、
  `.pnpm-workspace-state-v1.json`）；出现其他文件（如 `x.js`、`x.json`、`x.node`，它们在 CommonJS 查找中可能先于包目录命中）
  或非预期目录 → reject。读取任何包文件前，先逐级验证所有路径组件都是真实目录（不只是最后一级 lstat），再以不跟随链接的方式、
  带单文件和总量上限读取（T6）。
- **P4 identity 保留完整集合（无变化）。** 继续枚举全部入库的 manifest、workspace 配置和各类 lock（含 `yarn.lock`），
  并把 Git mode 也纳入（现在 `:541-549` 丢弃了 mode）。只按 basis 调整 S0 的「必须存在的文件」：
  tracked-lock 要求根 `package.json` 和一种 lock；D 要求 `pnpm-workspace.yaml` 和 `pnpm-lock.yaml`；
  A 只要求根 `package.json`。候选侧独立计算，与捕获时的完整集合逐项比较。
- **P5 根的分类与内容保护（补 G4，回应 R6 与 rev 3 复审 7）。** 交接要求 checkout 已封存（`_sealed_checkout` 成功）；
  返回 `None` 时状态为 `unsealed`，不交接（§3.5 C1）。封存后、交接前，记录验证 checkout 中**所有**外层 `node_modules`
  及其下全部条目的初始状态（路径、类型、mode、大小、inode；文件另记 mtime/ctime；有条目上限，超限视为 `unsealed`）。
  **目录身份只用 inode 和 mode 判定**，目录的时间只用来触发重新枚举（沿用 `check_prerequisites.py:458-463` 的语义），
  这样成功删除新增子项后不会因目录时间变化被误判为恢复失败。分三类：
  1. **初始根**：此时已存在的根，包括候选提交的内容（如 `fixtures/node_modules/mock.js`）。若与交接目标重叠，交接按现有规则
     `skipped`；若位于 C2 `edges` 中某条边的查找路径上，交接 `skipped`（`candidate_resolution_root`）。旧布局的 manifest 没有完整
     `edges` 时，任何不与交接目标重叠的初始根都保守地按 `candidate_resolution_root` 处理。
  2. **交接根**：经认证交接建立的根，由 guard 监控和复原（现有）。
  3. **新长出的根**：检查运行中出现、不属于前两类的外层 `node_modules`。
  - **恢复边界（回应 rev 4 复审 6）。** 保留现有的 supplied 共享顺序（`check_prerequisites.py:1465-1471、:1499-1502`，
    测试 `tests/lh/test_check_checkout_isolation.py:229-247`：supplied-1 写的文件 supplied-2 要能看到）：
    1. **每条命令（supplied 或 derived）结束时**：先**观察并记录**完整变化集合（交接根由 guard、初始根和新根按上面的初始状态比对），
       此时**不做任何恢复**；
    2. **连续的 supplied 命令**作为共享序列，之间不恢复；
    3. **第一条 derived 启动前、每两条 derived 之间**：调用 `_put_back`（恢复入库内容），删除初始根和新根中**未跟踪且被忽略**的
       新增条目（不属于候选提交，删掉不改变被验证的内容；删除前确认不是入库文件、不跟随链接），guard 复原交接根，然后确认恢复结果
       与初始状态一致；
    4. **实际启动前再确认一次**：与现有 guard 在启动前的再检查（`:1333-1341`）放在同一处，覆盖残留进程造成的变化；
    5. **最后一条命令之后**：先观察记录，再恢复并确认（单独调用一次 `_put_back`），结果记入该检查的 `dependency_residue`，
       供 §8 的验收资格使用。
  - 扫描失败、删除失败、恢复后与初始状态不符、目录或链接被替换、`_put_back` 失败（checkout 置为 `None`）、复原后无法确认：
    按 C1 的拒绝策略，后续所有检查不运行，记 `dependency_integrity`。不删除任何入库内容。
- **P6 ignore 判据（回应 R7 与 rev 3 复审 8）。** 分开判断，且以**实际将材料化的全部路径**为对象：
  1. **是否被忽略**：用 `git check-ignore --no-index --stdin -z -v -n`（`--non-matching`）批量查询全部材料化路径——manifest
     `entries` 中的每个目录（带尾斜杠）和每个文件、链接（不带尾斜杠），按真实类型构造查询。一条路径被忽略，当且仅当它有匹配规则
     且该规则不是取反规则（不以 `!` 开头）。不使用 `-v` 的进程返回码判断（命中取反规则时 `-v` 也返回 0）；进程本身失败为 `inspection_failed`。
     （本机 Git 2.54.0 已验证：输入必须 NUL 分隔；父目录已被排除时，子路径报告的是父目录的规则，取反规则不会被报告，
     与 Git「父目录被排除就不能重新包含」的语义一致。）
  2. **规则来源**：每条匹配规则必须来自入库且工作区内容与 HEAD 相同的 `.gitignore`；来自 `info/exclude`、全局 excludes 或
     未提交修改的 `.gitignore` 时 reject。
  3. **两处都查，且以复制后的真实目录为准（回应 rev 4 复审 7）**：捕获时在 arena 的真实目录上按调用方（S0）的规则查；
     验证交接时，**先复制、后查询**——在复制完成之后、任何命令拿到副本之前，对 checkout 中真实存在的全部材料化路径按**候选**的规则
     批量再查一遍（候选可以改 `.gitignore`，而 P4 identity 不含它，`dependency_environment.py:55-66`）。目录实际存在以后，
     Git 会读取目录内的 `.gitignore`（依赖包里自带的 `.gitignore` 也会被复制进来，`:68-85` 并不排除它）；这类规则来源不是入库文件，
     按第 2 条直接视为不合法。任何路径未被忽略或规则来源不合法 → 删除已复制内容并确认，状态为 `copy_failed_clean`
     （原因 `not_ignored_by_candidate`）；删除无法确认 → `copy_failed_dirty`，按 C1 拒绝整个检查集合。
     现有复制前的检查（`check_prerequisites.py:379-398`）保留，作为快速失败。
  4. 条目数大（数万条）时用一次批量 stdin 查询；超出条目上限归为 `resource`。阶段 1 在固定镜像上测量耗时。
     现有 Git 调用把 stdin 设为 `DEVNULL`（`dependency_environment.py:168-196`、`check_prerequisites.py:190-201`），
     要新增一个接受二进制 stdin、解析 NUL 分隔输出的调用；全部路径都不匹配时 Git 返回 1，属于正常结果。
  - 捕获侧和验证侧共用同一个规范化查询函数（`dependency_environment.py:364-376`、`check_prerequisites.py:379-389` 一起改）。
    测试断言的是这个函数的结论，而不是原始 Git 查询带不带斜杠的结果一致。

**规则 B：npm workspace 的子根（阶段 1）。** 版本来源仍是入库 `package-lock.json`。条件：

1. **根资格与布局资格拆开。** 现有 `_validate_npm_roots` 一开头就拒绝任何不等于 `["node_modules"]` 的根集合
   （`dependency_environment.py:480-481`），不能直接复用。拆成两步：`_qualify_npm_root`（根 `node_modules` 本身：
   标记、ignore、入库文件、安装记录与 lock 对照）和 `_qualify_npm_layout`（整个根集合：单根或规则 B）。
   根安装要通过 `_qualify_npm_root`，并满足 P1、P3。
2. 每个子根 `P/node_modules` 的 `P` 是 workspace 成员：入库 lock 中 `packages[P]` 存在，`node_modules/<name>` 是
   `link: true` 且 `resolved=P` 的条目，`P/package.json` 入库且 `name` 一致，实际链接满足 P2。
   lock 中**所有** workspace 链接都要核对，不只是有子根的那些。
3. 子根下每个包（所有深度）都是 P1 预期表中的位置，且版本相等；预期表列在子根下的位置在磁盘上都存在（optional 除外）。
4. 子根满足根约束：被忽略且规则来源合法（P6）、根下没有入库文件、是真实目录、祖先不是链接、`P` 下没有独立的 lock 或安装记录标记。
5. 任何一个子根不满足，整组 reject（T7）。

候选：happy-dom ×2、quill（`p93b.out` 只核对了第 2 条的部分链接、第 3 条的 lock→磁盘方向和直接依赖，见 §3.2 探针缺口）。
eicrud 当前因多根被拒；放开多根后按第 3 条和 P1 仍被拒（安装偏离 lock），且其子根有自己的安装记录，违反第 4 条。

**规则 D：pnpm workspace，根目录没有入库 `package.json`（阶段 1）。** 版本来源仍是入库 `pnpm-lock.yaml`。

1. 入库了 `pnpm-workspace.yaml` 和 `pnpm-lock.yaml`，HEAD 中没有根 `package.json`，lock 没有根 importer `.`。
2. 根 `node_modules` 是**纯虚拟 store**：顶层只允许 `.modules.yaml`、`.pnpm`、`.pnpm-workspace-state-v1.json`
   （白名单），不能有普通包目录，也不能有 `.bin`。`node_modules/.pnpm/lock.yaml` 与入库 lock 字节一致。
3. 其余每个根都是 importer，满足 P2。每个 importer 的预期解析关系（P1 的 pnpm 版本）从 lock 推出：
   - lock 的 `importers.<P>.dependencies/devDependencies/optionalDependencies` 每项给出 `version` 字段：
     形如 `1.2.3` 或 `1.2.3(peer@x)` 时，预期 `P/node_modules/<name>` 是指向
     `node_modules/.pnpm/<name 中的 / 换成 +>@<version 中的括号段按 pnpm 规则展开>/node_modules/<name>` 的链接；
     形如 `link:../x` 时，预期是指向该相对目录的 workspace 链接，目标须有入库 `package.json`。
   - store 内部（`.pnpm/<pkg>/node_modules/<dep>`）的链接由 lock 的 `snapshots` 推出（阶段 1 只支持 lockfile v9）。
   - 虚拟 store 目录名的编码规则（scope、peer 后缀、超长名的哈希截断）以 pnpm 自己写的 `node_modules/.modules.yaml`
     中的 `virtualStoreDirMaxLength` 为准；编码不了的条目 reject，不猜测。
   - 这些推导都在捕获侧（可用 PyYAML）完成，结果以规范化条目写进 manifest（§3.5 C2），验证侧只核对。
   - optique 的 lock 是 v9，importer 中有 20 个 `link:` 依赖（如 `@optique/core: link:../packages/core`），
     `.modules.yaml` 记录 `packageManager: pnpm@10.26.1`、`nodeLinker: isolated`（`optique-lock-links-20261212.out`）。
     P2 的 workspace 链接规则同样适用。
   - **支持范围：** 阶段 1 只支持 `nodeLinker: isolated`、lockfile v9、`.modules.yaml` 中 `packageManager` 为 `pnpm@10.x` 的安装；
     虚拟 store 目录名按该版本 pnpm 的 `dependency-path` 算法推导（不同大版本的超长名哈希算法不同，v9 与 v10 不一致）。
     npm alias、同一包的多个 peer 变体、`.pnpm/node_modules` 隐式提升层、workspace 包的提升链接、shim 形式的 `.bin`：
     能按该版本算法推导并核对的接受，推导不了的 reject。
4. 代码要同时改 5 处：`_validate_roots` 的两道检查（`:398` 要求有 manifest、`:400` 要求是 importer，根目录两道都会失败）、
   预检（`:739-758`）、正式捕获（`:838-864`）、`_identity_for_head`（`:552-555`）、writer 重算 identity（`:1169-1173`）。

候选：optique（importer 集合和已装 lock 一致来自 rev 1 探针；store 链接目标尚未逐条核对）。

**规则 A：lock 未入库，以安装记录为依据（`basis: installed-record`，阶段 2）。**

**A 改变了 T4 的信任基础**，不能说成「不削弱保证」。原来的 T4 是「装的就是项目锁定的」；A 只能保证
「装的是镜像里预装的这棵树，并且与项目入库的声明相符」。安装记录和磁盘上的包都来自同一棵未入库的树，
二者一致只说明树内自洽，不是独立的版本来源；例如声明 `^1.0.0` 却装了 2.0.0，名字和版本都对得上也照样通过，
所以要加 semver 校验，但 semver 也只能证明「满足声明范围」。

A 成立的前提（回应 R8）：

- **镜像可信，且有可执行的资格证明。** 「hosted」现在只代表预算有宿主上限（`run_json.py:125-128、:539-544`），
  证明不了依赖来自批准的镜像。所以 A 只在**可信 harness 提供资格证明**时启用：harness 通过一个只有它能写的通道
  （例如 run JSON 之外、由 harness 挂载的只读文件，路径由 `--dependency-attestation` 指定）给出
  `{task_id, image_digest, dependency_tree_digest, approved: true}`。捕获时计算同口径的依赖树摘要（即 capture manifest
  中全部条目的规范化摘要），与证明中的值相同才启用 A；缺少证明、摘要不符、任务不在批准集合中，都按「lock 未入库」处理（路由）。
- **评判用同一棵树：** 批准集合由离线流程生成：对每题比较任务镜像与 verifier 镜像的完整依赖树摘要（不是只比 `package.json`），
  一致才批准。meriyah 目前只比过 `package.json` 集合（§0），也要重新比较。
- **捕获时机：** 捕获发生在 agent 修改任何文件之前（`run_json.py:570`，Core 启动前），这一点现有流程已满足。
- **阶段 2 开工前要补齐的证明通道细节（不阻塞阶段 0、1）：**
  1. 通道本身要能认证：一个只靠 CLI 路径参数的文件，任何调用方都能伪造，且 task ID 可以来自 CLI 或 request ID
     （`cli.py:46`、`run_json.py:563-565`）。要用 harness 单独持有的文件描述符、受控的只读挂载点，或带签名的证明。
  2. 任务和镜像身份由 harness 侧核对，不接受证明文件里的自报字段。
  3. 依赖树摘要的规范化输入：每个条目的路径、类型、mode、文件 sha256、链接目标，排序后哈希；与 `_scan_manifest` 的私有文件
     过滤口径一致（`dependency_environment.py:636-674`）。
  4. 计算时机：正式 manifest 在移动根之后生成（`:892-915`）；预检要在不移动的前提下按同一口径算一次，二者都记录。
  5. 缺少证明、证明无效、读取失败、摘要计算超限分别归类，按 §4.2 的优先级处理。
  6. `lh.finished.dependency_capture` 增加 `attestation_sha256` 字段。A' 的两题也要各自建立批准记录。

条件：

1. 只有一个根 `node_modules`，被忽略且规则来源合法（P6），根下没有入库文件，没有 pnpm/yarn 标记
   （`.modules.yaml`、`.pnpm`、`.yarn-integrity`、`.yarn-state.yml`）。
2. HEAD 中没有任何 lock（`package-lock.json`、`npm-shrinkwrap.json`、`pnpm-lock.yaml`、`yarn.lock`、`bun.lock*`）。
   磁盘上被忽略的 lock 不参与，也不读取。`packageManager` 未设置或以 `npm@` 开头。
3. `node_modules/.package-lock.json` 是 npm v7+ 的记录（`lockfileVersion ≥ 2`），在读取上限内。
4. P1、P3 通过，预期表换成安装记录的 `packages`（同一套代码，basis 不同）。
5. 入库 `package.json` 中 `dependencies`、`devDependencies` 的每个名字都在记录中，装的版本满足声明的范围（回应 F2）：
   - 校验器用 Python 实现，只支持固定的语法：精确版本、`^`、`~`、`>=`/`<=`/`>`/`<`、空格连接的交集、`||` 并集、
     `x`/`*` 通配、连字符区间。其他写法（`file:`、`git+…`、`npm:`、`workspace:`、URL、tag 如 `latest`）一律 reject。
   - 预发行版：只有当范围本身带同一 `major.minor.patch` 的预发行标签时才允许（与 npm 默认一致，不用 `includePrerelease`）。
   - 同名出现在多个字段时，每个范围都必须满足。`optionalDependencies` 缺失可以，装了就必须满足。
   - 不调用项目自己的 `semver` 包（不可信代码）。每题实际用到的声明范围归档进 capture 记录，便于审计。
6. identity 按 P4：根 `package.json` 及全部 manifest。候选改了任何 manifest 或新增 lock，都停止交接。
7. capture 记录和 manifest 都写 `basis: "installed-record"` 和资格证明的摘要；现有布局写 `basis: "tracked-lock"`。

候选：meriyah、ink-grid、testem ×2（`p93b.out` 中这 4 题第 1–5 条的条件看起来满足；资格证明尚未建立）。

**规则 A'：入库了 `yarn.lock`，但树是 npm 装的（默认关闭，单独评审）。**

katex 声明 `packageManager: yarn@4.1.1` 并入库 `yarn.lock`，sql-formatter 入库 `yarn.lock` 但没有 `packageManager`；
两题的树都由 npm 装出（有 `.package-lock.json`，没有 yarn 标记）。放宽的是 T7 的判据：
「没有 yarn 标记」只是安装方式的线索，不能证明这次 npm 安装满足了仓库锁定的选择。
所以 A' 只作为开关（`--dependency-foreign-lock=yarn`，默认关）。打开时在 A 的基础上（包括资格证明）放宽两点（回应 R9）：
- 允许入库的 `yarn.lock`，记录 `foreign_lock: "yarn.lock"`，`yarn.lock` 纳入 identity；
- `packageManager` 允许未设置、`npm@*` 或 `yarn@*`（katex 是 `yarn@4.1.1`），其他值仍 reject；记录 `declared_manager`。
对 T4、T7 的影响：A' 承认「仓库声明用 yarn 锁定，实际评判用的是镜像里 npm 装的树」，这是比 A 更弱的保证，
只能靠资格证明中「verifier 用同一棵树」来支撑。是否打开由评审决定；不打开时这两题继续路由。

### 3.4 汇总

| 阶段 | 规则 | 题 | 数量 | 对 T4 的影响 |
|---|---|---|---|---|
| 1 | B（npm workspace 子根） | happy-dom ×2、quill | 3 | 版本来源仍是入库 lock |
| 1 | D（pnpm，根目录无 package.json） | optique | 1 | 版本来源仍是入库 lock |
| 2 | A（installed-record） | meriyah、ink-grid、testem ×2 | 4 | **改变信任基础**：可信 harness 资格证明 + 记录、磁盘、声明三方核对，`basis` 标明 |
| 3 | A'（默认关） | katex、sql-formatter | 2 | 同 A，并放宽 T7 和 `packageManager` |
| — | 继续路由，单独跟踪 | eicrud（当前因多根被拒；放开后仍因安装偏离 lock 被拒）、delegation（两个独立根，偏离各自 lock，无安装记录） | 2 | — |

issue 里提的「多个独立 npm 根」规则不做：唯一的实例 delegation 按它核对时 frontend 有 126 处版本不一致，应当 reject。

**适用范围矩阵（回应 F3）：** 新的公共前提不全面套用到已支持的布局上，否则会改变现有行为。
例如 `tests/lh/test_dependency_environment.py:36-48、:101-122` 的 pnpm fixture 在 lock 之外人工安装了 `dep`、
`@acme/shared`、`.bin/app-tool` 和没有 `package.json` 的 `localdep/version.js`，并被明确要求捕获（`:183-191、:207-214`）。

| 前提 | 旧 npm 单根 | 旧 pnpm | B | D | A / A' |
|---|---|---|---|---|---|
| P1 解析完整性 | 阶段 1 只记录（`resolution_warnings`），不拒绝；阶段 2 后评估是否收紧 | 不适用（旧 pnpm 路径不变） | 强制 | 强制（pnpm 版本） | 强制（预期表 = 安装记录） |
| P2 链接契约 | 只对 lock 中声明的链接（workspace `link: true`）执行新契约；其他已有链接保留现有边界检查（`dependency_environment.py:1360-1391`），不声称它们来自 npm | 只对 lock 中声明的 workspace 链接（`link:`）执行新契约；其他已有链接（如 fixture 中 `@acme/shared → ../../../shared`，lock 没有对应项，`tests/lh/test_dependency_environment.py:116-122`）保留现有边界检查 | 强制 | 强制 | 强制 |
| P3 双向比对 | 只记录，不拒绝 | 不适用 | 强制 | 强制 | 强制 |
| P4 identity | 强制（只增加 mode，行为收紧可接受） | 强制 | 强制 | 强制 | 强制 |
| P5 三类根 | 强制（验证侧通用） | 强制 | 强制 | 强制 | 强制 |
| P6 ignore 判据 | 强制 | 强制 | 强制 | 强制 | 强制 |

对旧布局有意收紧的地方（P4 的 mode、P5、P6）在 PR 中单列「兼容性变化」并迁移相应测试。
另外，writer 目前在复制时不重做 ignore 校验（`dependency_environment.py:1190-1197`），候选删掉 ignore 规则后 writer
仍会材料化（`tests/lh/test_dependency_environment.py:757-776`、`test_suite_flow.py:320-372` 期望如此）；
验证侧则会重查（`check_prerequisites.py:387-389`）。本设计保持这一差异：writer 的副本在 Core 捕获候选前就会被删除，
不会进入提交；验证 checkout 则要防止依赖被当作候选文件检查。

### 3.5 交接与数据契约

**C1 交接完整性（阶段 0，回应 R1）**

1. **摘要的来源唯一。** `capture_dependency_input` 对实际写出的 `manifest.json` 完整字节（`dependency_environment.py:903-914`）
   计算 sha256，放进 capture 记录。controller 在内存中持有这个值，不从磁盘重读后再「认证」。
2. **所有消费方绑定同一个值。** writer（`DependencySession._read_manifest`）、验证交接（经 `observed_command`
   传进包装进程的命令行参数）、guard、baseline（`baseline_check.py:104-139` 现在从磁盘重算，改为使用 capture 记录中的值）
   都核对同一个摘要。
3. **包装进程只读一次。** `run_observed` 读取、核对摘要、解析 manifest 各一次，得到的对象传给 `_hand_over` 和 guard；
   `_hand_over` 不再在 `manifest is None` 时自己重读（删掉 `check_prerequisites.py:367-371` 的隐式读取）。
4. **交接结果状态表：**

| 状态 | 含义 | 后续派生检查 |
|---|---|---|
| `absent` | 本次运行没有 capture（未启用、empty、非 hosted） | 照常运行，无依赖 |
| `identity_changed` | 候选改了 manifest 或 lock（合法变化，保留现有行为） | 照常运行，无依赖 |
| `occupied` / `candidate_resolution_root` | 目标被候选内容占用，或候选的初始根会改变解析（P5 第 1 类） | 照常运行，无依赖 |
| `capture_invalid` | 摘要不符、manifest 不可读或格式错 | **拒绝**，记 `dependency_integrity` |
| `unsealed` | `_sealed_checkout` 返回 `None`，拿不到可信的初始状态 | 不交接，照常运行，无依赖 |
| `copy_failed_clean` | 复制失败，清理后确认目标不存在 | 照常运行，无依赖，记原因 |
| `copy_failed_dirty` | 复制失败，清理未确认（`_remove_copied` 改为不忽略错误，逐项确认） | **拒绝**，记 `dependency_integrity` |
| `materialized_watched` | 复制成功，交接后校验通过（阶段 0 为 v1 校验，阶段 1 起加 P2 全树校验），guard 建立 | 运行，受 guard 保护 |
| `materialized_unwatched` | 复制成功，但 guard 建不起来或交接后校验失败 | **拒绝**，记 `dependency_integrity` |

5. **「拒绝」作用于整个检查集合，而不只是派生检查（回应 rev 3 复审 1）。** 交接在运行任何检查之前进行
   （`check_prerequisites.py:1245-1263`），而任务提供方的 supplied 命令与派生检查共用同一个 checkout
   （`tests/lh/test_verification_evidence_routing.py:425-465`），`ObservedPopen` 的拒绝只看 `source == "derived"`
   （`:1316-1346`）。所以处于拒绝状态时，本次观测的**所有**检查（含 supplied）都不启动，结果为失败并带
   `dependency_integrity`。非拒绝状态下，supplied 命令照原来的共享顺序运行。
6. **阶段 0 的交接后校验（v1）** 只包括：每个文件按清单核对大小和 sha256（现有）、链接不跑出 checkout（现有，
   `:405-412`）、目标路径的父目录都是真实目录、guard 能建立。P2 全树校验从阶段 1 起加入，阶段 0 的验收不依赖它。
7. 现有行为保留：候选改了 lock 时正常跳过交接（`tests/lh/test_verification_dependencies.py:256-275`）。
8. **wire 字段兼容：** 保留现有 `dependency_handoff.status`（`materialized` / `skipped`），新增 `dependency_handoff.state`
   承载上表的细分状态；拒绝状态额外在行上记 `dependency_prerequisite.kind = dependency_integrity`。
   消费方（`partial_review_feedback.py:1582-1592`、`baseline_check.py`、`verification_diagnosis.py`）按 `state` 读，旧字段不变。
   baseline 读不到 capture 摘要时仍按现有语义判为「不可比较」（`tests/lh/test_verified_baseline_control.py:559`）。

**C2 manifest 中的规范化预期条目（阶段 1，回应 R5）**

分工：捕获侧（可用 PyYAML 和项目模块）负责解析 npm/pnpm lock、workspace 成员和预期解析关系；
writer、验证、guard（只用标准库，`python -I`）只核对。manifest schema 升为 `long-horizon/dependency-manifest/v2`：

```json
{
  "schema": "long-horizon/dependency-manifest/v2",
  "basis": "tracked-lock | installed-record",
  "layout": "npm-root | npm-workspace | pnpm | pnpm-no-root-manifest",
  "roots": ["node_modules", "packages/a/node_modules"],
  "identity": {"<path>": "<mode> <blob>"},
  "entries": [{"path": "...", "kind": "dir|file|link", "mode": 0, "size": 0, "sha256": "...", "target": "..."}],
  "expected": [
    {"path": "node_modules/x", "package": "x", "version": "1.0.0"},
    {"path": "node_modules/a", "link": "workspace", "target": "packages/a", "manifest_blob": "<blob>"},
    {"path": "packages/a/node_modules/.bin/tool", "bin": "link", "target": "../tool/cli.js", "package": "tool", "bin_key": "tool"}
  ],
  "edges": [
    {"from": "packages/a", "name": "x", "to": "packages/a/node_modules/x", "kind": "required"},
    {"from": "", "name": "y", "to": "node_modules/y", "kind": "optional", "present": false}
  ],
  "bundled": [{"parent": "node_modules/p", "path": "node_modules/p/node_modules/q", "sha256_tree": "..."}],
  "attestation_sha256": null
}
```

- `entries` 描述要复制什么（与 v1 相同）；`expected` 描述复制后每个位置应当是什么；`edges` 是 P1 闭包核对用到的
  「来源位置 → 依赖名 → 预期落点」关系（含 `kind` 和捕获时是否存在），验证侧据此判断某个额外路径（如 P5 的初始根）
  是否落在某条边的查找路径上，不需要在包装器里实现完整的 Node 解析器。
- 验证侧的标准库核对函数放在 `check_prerequisites.py`，`dependency_environment.py` 导入它复用（不反过来）；
  writer 的 `_validate_entries`（`dependency_environment.py:1225-1264`）和验证侧 identity 计算（`check_prerequisites.py:273-288`，
  加 Git mode）要同步更新，不能只留 `target`。
- workspace 链接的 `target` 相对于 checkout 根，核对时在 checkout 中解析，不在私有 `roots` 中解析。
- v1 manifest 继续可读（旧布局不生成 `expected`/`edges`），读取 v1 时同样要求 C1 的可信摘要；v2 由新布局生成，
  旧布局在阶段 1 之后也生成 v2，但按 §3.4 矩阵只对其中声明的链接执行新契约。
- v2 增加的 `expected`/`edges` 会让 manifest 变大；仍保留 16 MiB 读取上限（`dependency_environment.py:911-914`），
  超限则 skip（`resource`）。阶段 1 在固定镜像上测量候选题的 manifest 大小和全树校验耗时。

---

## 4. 「非功能」回退：本阶段只做预检路由和可观测性

### 4.1 分类

| 类别 | 例子 | 本阶段处理 |
|---|---|---|
| 启动前能确定、与候选无关的布局问题 | 依赖布局不受支持（§3.4 最后一行） | **预检路由**到普通模式 |
| 启动前能确定的平台或资源问题 | 不支持描述符清理、磁盘放不下依赖副本 | **保持 `--lh`**（现有行为，与 issue 的兼容性要求一致），只在事件里记录 |
| 预检本身失败或判断不了 | Git 查询失败、截止时间到、run JSON 读不了 | 保持 `--lh`，记录 `inspection_failed`（各类上限单独记为 `resource`，同样保持 `--lh`） |
| 运行中 LH 内部错误 | `runtime_error`、`memory_pressure`、`DependencyIntegrityError` | **不回退**，原样交付 LH 的结果并记录。运行中回退另立设计（§4.4） |
| 与候选质量有关 | 检查失败、`not_repaired`、`verification_blocked`、预算耗尽 | 不回退，这是 LH 自己的结论 |

### 4.2 预检：唯一的决策表（回应 R2）

`unsupported_dependency_layout` 改为返回判定对象 `{status, reason_code, layout}`，**路由只看这张表**：

| status | reason_code 例子 | 路由？ |
|---|---|---|
| `supported` | — | 否，跑 LH |
| `unsupported_layout` | `npm_multi_root_independent`、`npm_untracked_lock`（无资格证明时）、`foreign_lock`（A' 关闭时） | **是** |
| `unsafe` | 只限三个子码：`install_drift`（安装偏离入库 lock）、`nested_install_record`（子目录有独立安装记录或 lock）、`root_not_ignored`（规则来源合法但根未被忽略） | **是**，单独计数 |
| `unsafe` | 其他（未知标记、链接越界、根下有入库文件、P6 来源不合法） | 否，跑 LH（capture 会 reject，由 LH 自身记录） |
| `resource` | 各类上限，不管底层是 `_Reject` 还是 `_Skip` | 否 |
| `inspection_failed` | Git 失败（`check-ignore` 返回码非 0/1 也算）、读取异常、截止时间到 | 否 |
| `not_applicable` | 无 `node_modules`、非 suite、显式关闭、不支持描述符清理、**非 hosted**、stdin、`--control-profile bounded`、显式 `--work-id` 恢复、显式 `--verify` | 否 |

**进入预检的前提：**

1. **完整、无副作用的参数归一化与校验（回应 rev 3 复审 2）。** 不再手工列举校验项，而是把现有的
   「namespace → `BenchmarkArguments` / `BenchConfig`」构造拆成两半：纯归一化与校验（含预算裁切后的有效值）放在前面，
   目录创建、task 文件写入（`_complete_options` 中 `cli.py:155-165` 的部分）放在路由决定之后。预检调用前一半，
   于是 `BenchmarkArguments.__post_init__`（`controller.py:399-496`，含 `--max-turns`、`--transport-recovery-attempts`、
   `--snapshot-max-total-bytes`、`--window-seconds`、`--verify`、finish reserve、reviewer uid/gid、work-id 成对、bounded 前提）、
   `BenchConfig`（`controller.py:508-517`、`pact_core/benchmark/types.py:23-38`）、MemGraph 成对（`cli.py:150-155`）、
   deadline-only turns（`run_json.py:545-559`）、`_validate_run_input` 全部被执行。任何一项失败：**不路由**，照常进入 LH，由 LH 按原逻辑报错。
2. **不路由会丢失执行约束的请求（回应 rev 4 复审 1）。** 普通入口只接收 run input（`machine_entry.py:220-232`），承载不了
   LH 的执行参数。所以以下请求一律判为 `not_applicable`，保持 LH：`--control-profile bounded`（交付 gate，`controller.py:770-774`、
   `candidate_gate.py:73-97`）、显式 Work 恢复（`--work-id`），以及**任何显式 `--verify`**（legacy 下同样写入
   `AcceptancePolicy.verify_command` 并由 Core 执行，`controller.py:2896-2911`、`pact_core/runtime/control_plane.py:595-614`）。
   这些排除条件只用于路由，与正式捕获是否运行无关（捕获的适用条件不变）。
3. **hosted 前提。** 只有正式捕获会运行的请求才可能被路由，即解析预算后有真实宿主上限（`run_json.py:539-544`）。
   这是**有意的行为变化**：现在 `test_lh_unsupported_dependency_route.py:114-117` 用只有 JSON timeout 的文档期待路由，迁移为带宿主上限。
4. **工作区与 S0 一致（回应 rev 3 复审 3）。** S0 由 `prepare_arena` 生成：复制工作区（不含 `.git`），在新仓库中
   `git add -A`，再强制加入调用方跟踪但被忽略的文件（`run_json.py:381-400`）。预检不用 `git status`（会折叠未跟踪目录、
   受用户配置影响），而是：
   - 用文件系统遍历（不进入 `node_modules`、`.git`、`.pact`，与 `prepare_arena` 的排除一致；有条目上限）列出所有 identity 名字的文件、
     所有 `.gitignore` 和所有 `.gitattributes`（回应 rev 8 复审：属性文件也决定入库转换，必须与 ignore 规则文件同等对待）；
   - 每个 HEAD 中的此类文件：磁盘上存在，且 `git hash-object --no-filters` 与 HEAD blob 相同、mode 相同；索引条目也与 HEAD 相同
     （见下面「调用方索引」）；磁盘上有、HEAD 中没有的 `.gitattributes` → 不一致。**不运行 clean 过滤器**
     （过滤器可能有外部副作用，`tests/lh/test_publication_converted_checkout.py:324-336`）；
   - **Git 语义一致（回应 rev 6、rev 7、rev 8 复审 1）。** S0 是在新仓库里、用新仓库的配置入库的，与调用方仓库的有效配置可能不同。
     预检不逐个追补属性，而是对「两边可能不同的 Git 输入」整体做保守判定。下面任一条不成立 → `inspection_failed`（`worktree_diverges`）：
     1. **配置来源受限。** 用**一次** `git config --list --null --show-scope --show-origin --no-includes` 读取全部配置记录
        （不按作用域分别查询：分别加 `--global` 时只读一个全局文件，`~/.gitconfig` 与 `$XDG_CONFIG_HOME/git/config` 同时存在时会漏掉后者；
        回应 rev 9 复审）。保留每一条记录（同一键在多个文件里出现时逐条检查，不取「有效值」），要求：
        `core.autocrlf` 在各作用域都未设置或为 `false`（新仓库不会继承调用方的本地覆盖，所以全局 / 系统值也要检查）；
        `core.eol`、`core.excludesFile`、`core.attributesFile`、`attr.tree`、`init.templateDir` 都未设置（`attr.tree` 让属性从另一棵树读取，
        两边不同，必须排除）；任何作用域都没有 `include.*` 或
        `includeIf.*`（条件包含无法在预检中可靠求值）；`$XDG_CONFIG_HOME/git/ignore`、`$XDG_CONFIG_HOME/git/attributes`
        （未设 XDG 时为 `~/.config/git/…`）不存在或没有有效规则；调用方的 `.git/info/exclude`、`.git/info/attributes`
        没有有效规则（「有效规则」指去掉空行和 `#` 注释行后还有内容；`git init` 默认模板生成的 `info/exclude` 只有注释，
        不算；linked worktree 按 `git rev-parse --git-common-dir` 定位）。环境变量 `GIT_ATTR_SOURCE` 等已由 `_git_env` 清除
        （`dependency_environment.py:159-165`）。这样两边能影响匹配和转换的只剩入库的 `.gitignore` / `.gitattributes`
        与 `core.ignoreCase`。
     2. **大小写两种语义都算。** 在 `-c core.ignoreCase=true` 和 `false` 下**分别**查询：`check-ignore` 覆盖全部相关路径——已入库的
        identity 文件、全部 `.gitignore` 和 `.gitattributes`、未入库的 identity 文件、依赖根内的全部文件、P6 的材料化路径；
        `check-attr` 只覆盖已入库的相关文件（identity、`.gitignore`、`.gitattributes`；依赖根内文件不会入库，不需要属性），
        以控制批量查询的耗时和内存。两种设置下的结论都必须满足下面第 3、4 条，且彼此相同
        （例如 `PACKAGE-LOCK.JSON`、`.GITIGNORE text eol=lf` 这类只在一种设置下生效的规则都会被发现）。
        实现细节：`check-attr` 用 `--all --stdin -z`，输出只列出**已指定**的属性，于是「没有列出」即未设置，不需要解析字符串
        `unspecified`（避免属性值恰好是这个字符串时的歧义）；已入库路径的 `check-ignore` 用 `--no-index`。
     3. **无转换。** 对所有已入库的相关文件，在两种设置下 `check-attr --all` 都不列出 `filter`、`text`、`eol`、`crlf`、`ident`、
        `working-tree-encoding` 中的任何一个，于是原始字节比较（`--no-filters`）就是正确的比较。
        继续不运行 clean 过滤器。
     4. **入库可达。** 每个已入库的 identity 文件和每个 `.gitignore`、`.gitattributes`，在两种设置下都满足下面之一：未被忽略
        （S0 的普通 `git add -A` 会收录它）；或在调用方 `caller_tracked(ignored_only=True)` 的强制加入集合中（`publication.py:51-87`）。
        例如入库的 `.gitignore` 含 `.GITIGNORE` 一行时，不区分大小写下它会忽略自身且不在强制集合中 → 不一致。
   - 每个磁盘上有、HEAD 中没有的此类文件：必须被忽略（批量 `check-ignore` 报告的是非取反规则，P6 同一函数），且规则来源是
     HEAD 中、内容未改动的 `.gitignore`；来源是 `.git/info/exclude`、全局 excludes 时视为不一致；
   - **调用方索引（回应 rev 4 复审 2）：** S0 还会强制加入「调用方索引中跟踪、但被忽略」的文件（`caller_tracked`，
     `publication.py:51-87` 用 `git ls-files --cached --stage --ignored --exclude-standard -z`）。所以预检读取调用方完整索引
     （`git ls-files --cached --stage -z`），要求：identity 文件、`.gitignore` 和 `.gitattributes` 的索引条目与 HEAD 完全相同（blob、mode）；
     任何依赖根（磁盘上发现的外层 `node_modules`）之下都**没有**索引条目；被忽略却在索引中的文件集合与 HEAD 中的相同。
   - **普通 `git add -A` 会收录的依赖根内文件（回应 rev 5 复审 1）：** 对每个依赖根下磁盘上**全部**文件的路径（只用文件名，不读内容；
     包括 `_PRIVATE_NAMES` 中不会被材料化的 `npm-debug.log`、`.npmrc` 等，`dependency_environment.py:68-85`），用 P6 的批量
     `check-ignore` 按入库 `.gitignore` 判断；任何一个未被忽略（例如 `!node_modules/dep/npm-debug.log` 这种重新包含），S0 的
     `git add -A` 就会收录它 → 不一致。条目超上限 → `resource`（与决策表和 P6 一致，所有上限都归为 `resource`）。
   - **子目录工作区：** 工作区不是仓库根（`git rev-parse --show-prefix` 非空，`publication.py:38`）时，调用方仓库的父级 `.gitignore`
     在 S0 中不存在，两边的忽略规则不同，直接判为不一致（保守；DeepSWE 的 `/app` 都是仓库根）。
   - 任何一条不满足或无法判断：`inspection_failed`（`worktree_diverges`），不路由。满足时，S0 中这些文件与预检所读的 HEAD 相同，
     依赖根下也没有被强制加入的文件，预检的结论在 S0 上同样成立。
5. **判定优先级。** 判定函数跑完**全部**检查后再汇总，不在第一个问题处提前返回（现在 `dependency_environment.py:739-740`
   会在缺 lock 时提前返回，跳过 `:484-487` 的安全检查）。汇总按固定优先级取最高者：
   `not_applicable` > 参数校验失败 > `inspection_failed` > `resource` > 不可路由的 `unsafe` > 可路由的 `unsafe` >
   `unsupported_layout` > `supported`。可路由的 `unsafe` 子码也按固定顺序取第一个：`install_drift` > `nested_install_record`
   > `root_not_ignored`（eicrud 同时有前两者，结果为 `install_drift`）。
   **各判定的适用域（回应 rev 4 复审 2）：** `install_drift`、`nested_install_record` 只在 npm workspace 域（根有 `node_modules`，
   且 lock 有 workspace 条目，即规则 B 的域）里判定。**独立多根**（根目录没有 `node_modules`，各子目录有自己的 `package.json`
   和 lock，彼此没有 workspace 关系，如 delegation）只做通用安全检查（是否被忽略、是否为真实目录、根下有无入库文件、链接是否越界），
   全部通过时结果为 `unsupported_layout` / `npm_multi_root_independent`；通用检查失败时为不可路由的 `unsafe`。
6. **时间。** 预检的时间计入总预算（§4.3），不再单独给 60 秒；剩余时间不足时判为 `inspection_failed`。

预检和正式捕获共用同一个判定函数。正式捕获时再判一次，capture 记录同时写 `preflight_status` 和 `capture_status`
（两个都保留，而不是只写一个 `preflight_mismatch` 布尔值）。

### 4.3 可见性：让 Jenkins 产物能区分 LH 和普通模式

**现在的缺口：** 路由只写 stderr（`process_cli/main.py:351`）。走普通模式时不会产生 `lh.enabled` 或 `lh.finished`，
aggregate 无法区分哪些分数来自 LH。

**不能直接在 `execute_source` 之前写一行 `lh.routed`。** `execute_source`（`machine_entry.py:278-296`）会自己新建
`OneShotWriter` 和随机 request ID，`sequence` 从 0 开始（`machine_io.py:206-216`）；而协议要求整条流只有一个
request ID、sequence 从 0 连续递增、恰好一个终止 result（`protocol/jsonl.py:37-74`）。先用另一个 writer 写一行，
就会出现两个 `sequence=0`。

设计：

1. **单一外层入口拥有整个生命周期（回应 R3）。** `main.py` 的 `--run-json … --lh` 分支改为：
   - 进程入口记录一次起点时间；
   - **一次**读取并解析 run input，在写第一条事件**之前**确定 request ID（输入里有就用输入的，没有才生成随机值）。
     现在 `execute_source` 先生成随机 ID（`machine_entry.py:283`），读输入后再重设（`:223`），出错路径还会再设一次
     （`:297-299`），第一条 `lh.routed` 如果用了随机 ID，整条流就不合法；
   - 一次性建立 `protocol_stdout`、信号处理、日志配置（现在归 `execute_source` 所有，`machine_entry.py:278-327`），
     然后分派到 LH 或普通执行。两条分支都接受这个外层的 writer、已解析输入和预算对象，自己不再建；
   - 外层负责启动异常和取消：**输出可写时**保证恰好一个终止 result；**输出中断**（broken pipe 等）时沿用现有协议——
     不重试、不再写入、取消并清理、以非零码退出，终止 result 至多尝试写一次（`machine_io.py:197-234`、
     `machine_entry.py:320-327`；现有测试 `tests/unit_tests/process_cli/test_machine.py:714-725`、`test_machine_io.py:437-451`）。
   - 信号处理只装一次：`cli.py:312-325` 直接安装 SIGINT/SIGTERM handler 的路径在这个入口下不再重复安装。
   `execute_source` 保留为无 `--lh` 时的入口，内部改为调用同一套分派函数。
2. **`lh.routed` 的字段全部封闭：**
   `{decision: "ordinary", stage: "preflight", status, reason_code, layout, roots_count, controller_rev}`。
   `status`、`reason_code` 取 §4.2 的枚举；`layout` 取固定标签（如 `npm-multi-root`、`npm-untracked-lock`、
   `pnpm-no-root-manifest`）。不透传异常原文、路径、Git 输出（与 `run_json.py:624-690` 和 README 中「封闭标签」的做法一致）。
   协议模型允许新的 event type（`protocol/model.py:620-636`）。
3. **`lh.finished` 增加 `dependency_capture`（回应 F4）：**
   `{preflight_status, preflight_reason_code, capture_status, basis, layout, roots_count, reason_code}`，同样是封闭字段。
   每种情况都有明确的观测值：未启用 `disabled`、非 hosted `not_applicable`、无根 `empty`（现在 `run_json.py:485` 会把 empty
   转成 None，改为保留）、成功 `ready`、`skipped`、`rejected`。
   在 `lh.enabled` 之前就失败的启动（`run_json.py:570-590`）没有 `lh.finished`。`OneShotRunResult` 没有 metadata 字段
   （`protocol/model.py:745-763、:816-856`），所以把封闭的 `{preflight_status, startup_failed: true}` 放进已有的
   `RuntimeErrorInfo.details`，保留原有错误详情，并加 encode/decode 往返测试。
4. **预算（回应 R3 与 rev 3 复审 4）：** 外层只创建**一次**现有的 `DeadlineBudget`（`run_json.py:257-355`），两条分支消费同一个
   已解析的预算对象，各自遵守其中对应的截止。现有语义全部保留：调用方模型起点取 `min(caller_origin, entry)`
   （调用方在进程前已用掉的时间继续计入，`tests/lh/test_run_json_host_budget.py:338-369`）、相对宿主上限、绝对宿主截止、
   hosted 时 JSON timeout 的硬上限、控制器截止、发布截止与预留。新增的只有：预检耗时从同一预算中扣除。
   - 启动前预算就已失效的请求仍返回 `INVALID_ARGUMENTS`（同文件 `:426-455、:607-619`）；有效请求在预检期间耗尽预算时，
     以超时 result 结束，不启动模型。
   - 普通执行接收这个预算对象，不再用 `run_input.timeout_seconds` 重新计时（`machine.py:525-529`）。它的清理步骤在主超时之外
     （最多 7 步、每步 5 秒，`machine.py:50、:431-480`），所以主截止取
     `min(budget.deadline_unix, budget.hard_deadline_unix − 35 秒)`——**模型截止和硬截止减清理预留两者中较早的**
     （回应 rev 4 复审 3：只用硬截止会让显式模型预算比宿主上限更严时多跑，例如模型预算 5000 秒、调用方起点为入口前 900 秒、
     宿主上限 10000 秒时，模型截止是入口后 4100 秒，不能放宽到 9965 秒；`README.md:110-115`）。实际启动模型前再按当前时间重算剩余时间；
     每一步清理超时取 `min(5 秒, 距硬截止的剩余时间)`。主截止已过时不启动模型。
5. stderr 那一行保留，方便人看。

**aggregate 指标**（不只按 `mode` 拆分，避免选择偏差）：

| 指标 | 用途 |
|---|---|
| 固定 113 题、按「请求了 LH」计的总成绩 | 分母不随回退变化，困难题不会被动态剔除 |
| 实际走 LH 的题的成绩和分母 | 评估 LH 本身 |
| 每题的路由决定、`reason_code`、`layout` | 定位新增的路由 |
| **新增路由的题集合**（与固定镜像版本下的基线集合比较） | 回归检查：只看比例会漏掉「修好两题、又坏了两题」 |
| LH 内部失败率（`internal_failure=true`） | 不被普通模式的成功掩盖 |
| `ready` 但未 `materialized`、`materialized` 但 `watched=false`、交接后没有真正执行到断言的比例 | 发现材料化和验证层的问题 |
| 最终 verifier reward 与交付来源 | 区分效果与机制 |

### 4.4 运行中回退：本阶段不做，另立设计

rev 1 提出「LH 内部错误且剩余预算够时，在同一工作区以普通模式续跑」。本版删除，原因如下：

- `internal_failure=true` 时 LH 仍可能已经把封存的候选应用到调用方工作区（`run_json.py:598` 的发布条件不排除内部失败，
  README 也写明允许这样做）。此时再跑普通模式，会改写已由 `publication.selected_tree` 认证过的工作树，
  最终交付与 `lh.finished` 里的发布证据不再一致。
- 发布可能在写入之后失败，留下部分写入的工作区（`publication.py:539-565`）。
- writer 的 join 超时时，控制器拒绝发布（`controller.py:840-855`），因为 writer 可能还在运行；此时不能再启动另一个 writer。
- `runtime_error` 是宽泛的出口（`controller.py:816-837`），既包括环境问题，也包括程序缺陷和状态损坏，
  分不出哪些重试是安全的。
- `DependencyIntegrityError` 走的路径各不相同：捕获回滚失败在 `lh.enabled` 之前抛出（`run_json.py:472-475`）；
  writer 清理失败经过控制器的操作重置（`controller.py:3439-3459、:3514-3516`）。

将来如果要做运行中回退，前置条件至少包括：

1. 确认原 writer 和 publisher 已经停止。
2. 确认调用方工作区相对基线的状态；已发布、部分写入、取消、停止未确认、完整性失败的情况一律禁止自动重试。
3. 两次尝试各有独立的输出目录和可审计结果，usage 合并，各自的退出状态和失败原因都保留。
4. 只有一个最终发布决策，写明最终工作树来自哪次尝试。
5. 外部 session ID 的语义（`run_json.py:565` 的 `lh-<request_id>` 与普通模式 `machine.py:261-265` 的 session）明确定义。

### 4.5 怎么避免回退掩盖真实 bug

- 只有 §4.2 决策表中标为「是」的组合会触发路由，新增组合要改代码、加测试。
- 测试断言受支持的布局（根 pnpm、根 npm + 入库 lock、规则 B、D、A 的正例）永远不会被路由。
- aggregate 用「新增路由的题集合」做回归检查（§4.3），比例只作为补充；要有一个测试构造「修好两题、同时新误路由两题」，
  证明这个检查能发现它。
- 总开关 `JIUWENSWARM_LH_ROUTING=off` 关闭预检路由，用于测量 LH 的纯能力。

---

## 5. 分阶段实施与改动文件

| 阶段 | 内容 | 目标题 | 可独立评审 |
|---|---|---|---|
| 0 | 修现有缺口：G1（manifest 只读、chmod 失败入记录）、§3.5 C1（摘要来源唯一、所有消费方绑定、包装进程只读一次、交接状态表，含 G2、G3）；预检决策表与无副作用参数校验（§4.2）；外层生命周期、`lh.routed`、`lh.finished.dependency_capture`、统一预算（§4.3）；`SOURCE.json` 被改文件的哈希 | 0（行为上只更安全） | 是 |
| 1 | §3.5 C2（manifest v2 与预期条目）；公共前提 P1–P6（按 §3.4 矩阵适用）；Python 范围校验器（P1 与规则 A 共用）；规则 B、D | happy-dom ×2、quill、optique（候选） | 是 |
| 2 | harness 资格证明（`--dependency-attestation`）与离线批准流程；规则 A（Python 范围校验器已在阶段 1 随 P1 实现） | meriyah、ink-grid、testem ×2（候选） | 是 |
| 3 | A' 开关（默认关），单独评审 | katex、sql-formatter | 是 |
| 另立 | G7 缺工具误判（kea `resolve`）的修复；运行中回退的设计 | — | 是 |

阶段 0 不依赖 A 的镜像证明，也不需要先修 G7 或做运行中回退。

**改动文件：**

| 文件 | 阶段 | 改动 |
|---|---|---|
| `jiuwenswarm/lh/dependency_environment.py` | 0–2 | 判定对象；manifest 摘要；`_seal_input`（G1）；writer 核对摘要；P1、P3、P4、P6；`_qualify_npm_root` / `_qualify_npm_layout` 拆分；规则 B、D、A；manifest v2；预检与捕获共用判定 |
| `jiuwenswarm/lh/check_prerequisites.py` | 0–1 | 只读一次 manifest、核对摘要、删掉 `_hand_over` 的隐式重读；交接状态表；`_remove_copied` 逐项确认；从第一条派生检查起拒绝；P2 标准库核对函数；P5 三类根；P6 |
| `jiuwenswarm/lh/harbor_unified/candidate_artifacts.py` | 0 | 把 manifest 摘要传给 `observed_command` |
| `jiuwenswarm/lh/controller.py` | 0 | 持有摘要，传给验证入口（`:761`）；`BenchmarkArguments` / `BenchConfig` 的校验可在不写文件的情况下被预检调用（§4.2 前提 1） |
| `jiuwenswarm/lh/baseline_check.py` | 0 | 使用 capture 记录中的摘要，不再从磁盘重算（`:104-139`） |
| `jiuwenswarm/lh/run_json.py` | 0 | 预检在参数校验和 hosted 判定之后、按决策表分派；预检时间计入预算；保留 empty；`lh.finished.dependency_capture`；启动失败的 metadata |
| `jiuwenswarm/lh/cli.py` | 0、2、3 | 把 `_complete_options` 拆成纯归一化与校验（含 MemGraph 成对）和路由后才执行的文件操作；信号处理不在该入口重复安装（`:312-325`）；`--dependency-attestation`、A' 开关、路由总开关的解析与传递（`:213-220`） |
| `jiuwenswarm/channels/process_cli/main.py` | 0 | 外层入口：一次解析输入、先定 request ID、建 stdout/信号/日志、分派 LH 或普通执行 |
| `jiuwenswarm/channels/process_cli/machine_entry.py` | 0 | 拆出接受外层 writer、已解析输入、预算的执行函数；`execute_source` 改为调用它 |
| `jiuwenswarm/channels/process_cli/machine.py` | 0 | 接收绝对截止；主超时扣除清理预留 |
| `jiuwenswarm/lh/partial_review_feedback.py` | 0 | handoff 投影（`:1582-1585`）增加交接状态、`basis` |
| `jiuwenswarm/lh/verification_diagnosis.py` | 0 | 确认新交接状态进入诊断；本阶段不改归因（G7 另修） |
| `jiuwenswarm/lh/SOURCE.json` | 每阶段 | 更新被修改文件的哈希；最后按实际修改集合重算剩余历史偏差 |
| `jiuwenswarm/lh/README.md`、`README.en.md` | 每阶段 | 新布局、`basis` 与资格证明、路由事件、兼容性变化 |
| `tests/lh/`、`tests/` 下 Process CLI 测试 | 每阶段 | 见 §6 |

---

## 6. 测试计划

在 ali-server 的 `~/lh-gate-run/testenv` 上运行，basetemp 和 TMPDIR 放在 `~/lh-gate-run/tmp-deps93/`。
基线：`2e47cb5f6` 上 `test_dependency_environment.py`、`test_verification_dependencies.py`、
`test_lh_unsupported_dependency_route.py`、`test_dependency_platform.py` 共 108 passed
（2026-12-12，`git archive` 副本运行；当时没有保存完整的 pytest 输出，实现前重跑一次并存档）。

**必须迁移的已有断言（回应 F5）：**

| 阶段 | 已有测试 | 冲突 | 改法 |
|---|---|---|---|
| 0 | `test_lh_unsupported_dependency_route.py:71、:76、:85-86、:93-94、:101` | 断言原始字符串或 `is None`，判定对象上线后失效 | 改为断言 `status`、`reason_code` |
| 0 | 同文件 `:114-117` | 文档只有 JSON timeout，没有宿主上限，却期待路由 | fixture 加上宿主上限；另加「非 hosted 不路由」用例（有意的行为变化） |
| 0 | 同文件 `:124-131` | 期待禁用、benchmark、stdin、文件不可读时保持 LH；语义不变，只是返回类型变了 | 改为断言判定对象为 `not_applicable` / `inspection_failed` |
| 0 | 同文件 `:134-161` | mock 返回字符串，并拦截旧的 `execute_source` | 改为 mock 判定对象，断言外层分派和完整 JSONL |
| 0 | `test_lh_run_json.py:298-315` | 精确比较 `lh.finished` 字段集合 | 加入 `dependency_capture` |
| 0 | `test_verification_dependencies.py:57-66、:171-188` | 交接只传目录路径 | 改为同时传摘要 |
| 0 | `test_verification_evidence_routing.py:189-192` | 同上 | 同上 |
| 2 | `test_lh_unsupported_dependency_route.py:39-61` 的 `npm_repo(track_lock=False)` 以及 `:82-88`、`:114-117` | 这个 fixture 就是规则 A 的正例形态 | 原 fixture 转成 A 的正例（带资格证明）；这两个用例改用真正不受支持的 fixture（delegation 形态），另加「无资格证明时仍路由」 |
| 1 | `test_dependency_environment.py:183-191、:207-214` | 旧 pnpm fixture 有 lock 之外的人工安装 | 按 §3.4 矩阵，旧 pnpm 不适用 P1/P3，断言不变；加一条测试锁定这一点 |

**同时要回归的已有测试：** `test_verification_evidence_routing.py:199-284`（依赖污染、复原失败、链接替换）、
`test_suite_flow.py:320-375`（候选删除 ignore 规则）、`test_verified_baseline_control.py:418、:559`（依赖绑定、捕获不可读）、
`test_lh_run_json.py:383-410、:674-686`（内部错误和发布失败保留）、`test_run_json_host_budget.py`（宿主截止和发布预算）、
`test_controller_memory_diagnostic.py:453-484`（内存压力诊断）、`test_dependency_environment.py:295-315`（依赖根下的入库内容受保护）。

### 6.1 正例

| 组 | 用例 | 期望 |
|---|---|---|
| B | npm workspaces，根 + `packages/a/node_modules`，链接与 lock 一致 | `ready`，roots 含子根；验证 checkout 的 `packages/a/node_modules/.bin/<tool>` 存在 |
| B | 合法提升：子包的依赖由 lock 放在根 | `ready`（P1 不误拒） |
| D | pnpm workspace，根目录无 `package.json`，根 store 只有白名单条目 | `ready` |
| A | 只入库 `package.json`，被忽略的 `package-lock.json`，有 `.package-lock.json`，声明都满足范围，带有效资格证明 | `ready`，`basis=installed-record`，`.bin/vitest` 被交接 |
| A' | 开关打开，同 A 外加入库的 `yarn.lock`、`packageManager: yarn@4.1.1`（katex 的真实形态），无 yarn 标记 | `ready`，`foreign_lock=yarn.lock`，`declared_manager=yarn@4.1.1` |
| B / A | 平台 optional 包（如 `@esbuild/linux-x64` 装了、`@esbuild/darwin-arm64` 没装） | `ready` |
| 路由 | 上述每种布局 | 判定为 `supported`，不路由 |
| 兼容 | benchmark、stdin、`--no-dependency-materialization`、不支持描述符的平台、路由总开关关闭、bounded、`--work-id` | 不路由（benchmark、stdin、显式关闭、平台与现在相同） |
| 有意变化 | unhosted（只有 JSON timeout） | 现在会被路由，改后不路由 |
| 保持现状 | 有入库 `package-lock.json` 的单根安装 | `ready`，`basis=tracked-lock` |

### 6.2 反例与失败路径（按五类写期望）

**① capture 判定**（期望 `rejected` 或 `skipped`，arena 不变）：

| 组 | 用例 |
|---|---|
| P1 传递依赖 | lock 要求 `packages/a/node_modules/y/node_modules/x@2`，安装记录和磁盘都缺，根有 `x@1`（R4 的反例）；整个子根缺失；lock 要求放在根、磁盘却在子根提供同版本 |
| B | 子根里多出不在预期表里的包；子包版本与预期不同；`P` 下有独立 lock 或安装记录；子根是符号链接；某个 workspace 链接没有子根但目标错误 |
| workspace 链接 | 链接目标与 lock 不同；`link` 类型两边不一致；目标没有入库 manifest；`name` 不一致；悬空链接 |
| D | 根 store 有普通包目录或 `.bin`；`.pnpm/lock.yaml` 与入库 lock 不同；子根不是 importer；importer 依赖链接到错误的 store 目录；虚拟 store 名编码不了 |
| A / A' | 无资格证明或摘要不符；声明不在记录里；版本不满足范围；不支持的范围语法；预发行版；记录与磁盘不同；scoped 或嵌套包多出；条目缺 `version`；有 yarn/pnpm 标记；`packageManager` 冲突；A' 关闭时入库了 `yarn.lock` |
| ignore | 入库的取反规则（`!cli/node_modules/**`）；`**/node_modules/**` 后跟子内容例外；工作区修改过但未提交的 `.gitignore`；只有 `info/exclude` 或全局 excludes 命中；带斜杠与不带斜杠的目录查询结论一致；单个子根未被忽略 |

**② writer 与验证交接**（期望交接状态如 §3.5 C1）：identity 变化（新增、删除、改名 manifest 或 lock；D 的候选新增根
`package.json`；A' 的候选改 `yarn.lock`）→ `identity_changed`；摘要不符 → `capture_invalid`；第一次读 manifest 失败
（不得再有隐式重读）→ `capture_invalid`；部分复制后清理成功 → `copy_failed_clean`；清理未确认 → `copy_failed_dirty`；
guard 建不起来 → `materialized_unwatched`；候选提交了 `fixtures/node_modules/...` → 不被删除，按 P5 第 1 类处理。
capture、writer、验证三处对同一 fixture 的判定一致。

**③ 检查执行**：拒绝状态下**第一条**派生检查就不运行；检查长出新的 `node_modules` → 在下一条检查开始前被删除并记入
`dependency_residue`；删除失败 → 后续不运行；改了工具后检查自己通过 → 记 residue，且不具备验收资格（§8）。

**④ 事件协议**：普通、LH、预检路由三种流程，以及输入显式给出 request ID、参数校验失败、截止已过、取消、
`lh.enabled` 之前的启动失败、capture 为 empty，都用 `protocol.jsonl.decode_jsonl` 校验整条输出：
单一 request、sequence 连续、session 合法、恰好一个 result；字段为封闭枚举。输出中断（broken pipe）不在此列，
按 ⑥ 中「生命周期 / 输出中断」一行单独验证（不重试写入、非零退出、终止 result 至多尝试一次）。

**⑤ 预检与恢复**：Git 查询失败与「未忽略」区分；各类读取上限归为 `resource`；工作区相对 HEAD 有未提交的 identity 文件
或 `.gitignore` 修改 → 不路由；非 hosted → 不路由；`--control-profile bounded` 缺 `--verify` 等参数错误 → 不路由，
由 LH 报错；aggregate 能发现「修好两题、同时新误路由两题」。另需一条真实 `python -I` 启动包装进程的测试。

**⑥ rev 4 新增的用例：**

| 组 | 用例 | 期望 |
|---|---|---|
| C1 集合级拒绝 | 同时有 supplied 和派生检查，交接为 `copy_failed_dirty` / `materialized_unwatched` / `capture_invalid` | supplied 也不启动，全部结果带 `dependency_integrity` |
| C1 | `_sealed_checkout` 返回 `None` | `unsealed`，不交接，检查照常运行 |
| 参数 | `--max-turns 0`、`--transport-recovery-attempts 11`、`--snapshot-max-total-bytes 0`、`--window-seconds 0`、`--verify ' '`、`--max-role-calls 0`、`--review-interval 0`、finish reserve 超过有效预算 | 不路由，LH 原样报错 |
| 参数 | 合法的 `--control-profile bounded --verify …`、显式 `--work-id` | `not_applicable`，不路由 |
| 一致性 | HEAD 没有 `package-lock.json`，磁盘上有、只被 `.git/info/exclude` 忽略；identity 文件在一个未跟踪目录里（`git status` 会折叠）；用户配置 `status.showUntrackedFiles=no` | `inspection_failed`（`worktree_diverges`），不路由 |
| 一致性 | 磁盘上的 lock 被入库且未修改的 `.gitignore` 忽略（meriyah 形态） | 可以路由 |
| 优先级 | 缺 lock 同时根是符号链接；eicrud 形态（版本偏差 + 子目录安装记录） | 前者不路由（不可路由的 `unsafe` 优先）；后者 `unsafe` / `install_drift` |
| 生命周期 | 输出中断 | 不重试写入、非零退出，终止 result 至多尝试一次 |
| 生命周期 | 启动失败 | `RuntimeErrorInfo.details` 含封闭字段，encode/decode 往返一致 |
| 预算 | 调用方起点早于进程入口 900 秒；启动前预算已失效；预检期间耗尽 | 900 秒计入；`INVALID_ARGUMENTS`；超时 result 且不启动模型 |
| 预算（路由分支） | hosted、真正路由到普通执行：模型预算 5000 秒、调用方起点为入口前 900 秒、宿主上限 10000 秒 | 普通执行的主截止为入口后 4100 秒，不是 9965 秒 |
| P1 | lock 要求 `packages/a/node_modules/x@2`，整个子根不存在（只有根 `node_modules`） | 走 B 的严格路径并 reject（不退回旧单根） |
| P1 | 可选依赖 `y` 已安装，其必需依赖 `x` 缺失（lock 中 `x` 因 optional 子树被标 `optional`） | reject |
| P1 | 必需边在预期表里找不到落点；`inBundle` 内容缺失 | reject |
| P3 遮蔽 | 新布局中 `node_modules/x.js` 与 `node_modules/x/` 并存；非预期的普通文件或目录 | reject |
| P2 兼容 | 旧 pnpm fixture 中 lock 未声明的 `@acme/shared → ../../../shared` | 保持现有行为（capture 成功） |
| `.bin` | pnpm shim 模板不符；shim 指向非 `bin` 映射中的文件或根外路径；npm 布局中 `.bin` 是普通文件 | reject |
| P5 | 候选提交了 `fixtures/node_modules/mock.js`；第一条检查在其中新增被忽略的 `tool/index.js` | 新增文件在下一条检查前被删除，`mock.js` 保留；删除失败则后续不运行 |
| P5 | 最后一条检查污染了交接根或初始根 | 该检查的 residue 有记录，`acceptance_eligible=false` |
| P6 | 可重新包含深层文件的规则组合：`node_modules/**`、`!node_modules/**/`、`!node_modules/x/keep.js`（本机 Git 2.54.0 已验证 `keep.js` 未被忽略，批量查询报告的是第 3 行取反规则）；候选修改 `.gitignore` 使某个交接文件不再被忽略；依赖包自带的 `.gitignore` 在复制后为某些路径提供规则 | 捕获 reject；验证交接为 `copy_failed_clean`（`not_ignored_by_candidate`），清理无法确认则 `copy_failed_dirty` |
| 验收资格 | `Tests: 0 total`；改了运行器后检查自己通过；residue 超过 20 条被截断但其中有安装文件变化 | `acceptance_eligible=false` |
| 路由（rev 4 复审 1） | hosted、布局不支持、默认 legacy profile、显式 `--verify` | `not_applicable`，不路由 |
| 一致性（rev 4 复审 2） | HEAD 无根 lock，`node_modules/dep/index.js` 已被强制加入调用方索引但未提交；反向：HEAD 中强制跟踪的被忽略 lock 已从索引移除 | `inspection_failed`，不路由 |
| 适用域（rev 4 复审 2） | delegation 形态（独立多根，各有 lock，安装偏离各自 lock） | `unsupported_layout` / `npm_multi_root_independent`，不产生 `install_drift` |
| P1 范围（rev 4 复审 4） | workspace `a` 声明 `x: "2.0.0"`，`packages/a/node_modules/x` 在 lock、记录、磁盘都缺，根有 `x@1.0.0`；lock 源码条目漏了某个声明 | reject |
| P1 三方 | 已安装的 optional 包不在安装记录中，或版本与 lock 不同 | reject |
| `.bin` 提供者（rev 4 复审 5） | 根 `node_modules/.bin/rimraf` 指向 `../fstream/node_modules/rimraf/bin.js`（同键、同在根内、版本不同，取自 `jiuwenswarm/channels/web/frontend/package-lock.json` 的真实双版本） | reject |
| P5 共享序列（rev 4 复审 6） | supplied-1 写 `out/product.txt`，supplied-2 检查它存在，随后 derived 看到干净候选 | 三条都通过（与 `test_check_checkout_isolation.py:229-247` 一致） |
| P5 恢复后目录时间 | 删除初始根中的新增文件后目录 mtime 改变 | 恢复确认通过（不按时间判定目录身份） |
| 一致性（rev 5 复审 1） | 入库规则 `node_modules/**`、`!node_modules/dep/`、`node_modules/dep/**`、`!node_modules/dep/npm-debug.log`，磁盘上有未跟踪的 `npm-debug.log`（不在 manifest 中）；identity 文件带 `filter`/`eol` 属性；工作区是仓库子目录 | `inspection_failed`（`worktree_diverges`），不路由；不运行 clean 过滤器 |
| P1 peer（rev 5 复审 2.1） | `package.json` 中 peer `x` 必需，lock 中 `peerDependenciesMeta.x.optional=true`，`x` 未安装 | reject |
| P1 link 版本（rev 5 复审 2.2） | `packages/a` 依赖 `b: "^2.0.0"`，`node_modules/b → ../packages/b`，`packages/b/package.json` 的 version 为 `1.0.0` | reject |
| `.bin` 可执行（rev 5 复审 3） | `packages/a/node_modules/tool`（2.0.0）的 `cli.js` 为 `0644`，根 `node_modules/tool`（1.0.0）的为 `0755`；或子根缺少 `.bin/tool` | reject（不会落到祖先的 1.0.0） |
| Git 语义：大小写匹配 | 入库规则 `PACKAGE-LOCK.JSON`，磁盘上是 `package-lock.json`（本机 Git 2.54.0 已验证：`ignoreCase=true` 时命中、`false` 时不命中） | `inspection_failed`（`worktree_diverges`），不路由 |
| Git 语义：规则文件自身可达 | 入库的 `.gitignore` 含 `.GITIGNORE`、`node_modules/`、`package-lock.json`，调用方区分大小写 | 同上（不区分大小写时 `.gitignore` 会忽略自身，且不在强制加入集合中） |
| Git 语义：属性 | 入库 `.gitattributes` 含 `.GITIGNORE text eol=lf`（本机已验证：只在 `ignoreCase=true` 时 `text: set`、`eol: lf`）；`.gitignore` 带 `ident` | 同上 |
| Git 语义：配置作用域 | 全局 `core.autocrlf=input` 而调用方本地为 `false`；任一作用域有 `includeIf`；`init.templateDir` 已设置；`~/.config/git/ignore` 有有效规则；linked worktree 的公共目录下 `info/attributes` 有有效规则；任一作用域设置了 `attr.tree` | 同上 |
| Git 语义：属性文件三方核对 | `.gitattributes` 在磁盘上被改过（与 HEAD 不同）；索引中的 `.gitattributes` 与 HEAD 不同；磁盘上有未入库的 `.gitattributes` | 同上 |
| Git 语义：默认模板 | 调用方 `.git/info/exclude` 只有 `git init` 默认模板的注释行 | 不因此判不一致（正例） |
| Git 语义：两个全局文件（rev 9 复审） | `~/.gitconfig` 只有 `user.name`，`$XDG_CONFIG_HOME/git/config` 设置 `core.autocrlf=input`（或 `attr.tree`）；另一用例在 `~/.gitconfig` 中有 `includeIf` | 不一致（本机 Git 2.54.0 已验证：`git config --global --list` 看不到 XDG 文件里的 `core.autocrlf`，单次 `--list --show-origin --no-includes` 两个文件和 `includeIf` 记录都能看到） |
| Git 语义：属性只在索引中 | 磁盘和 HEAD 都没有 `.gitattributes`，但索引里有一份 | 不一致 |
| 测试隔离 | 以上 Git 语义用例 | 每个用例用临时 `HOME` / `XDG_CONFIG_HOME`、`GIT_CONFIG_NOSYSTEM=1` 运行，且这些设置要实际传进 Git 子进程（`_git_env` 只清除 `GIT_*`，`HOME`、`XDG_CONFIG_HOME` 需由测试显式设置）；每种条件单独一个用例，并保留原有的可路由正例 |

### 6.3 变异验证

逐条删掉或反转规则中的条件：P1 的传递依赖推导、P2 链接目标核对、P3 的反向检查、A 的资格证明核对和范围校验、
identity 中的 Git mode（用同一 blob 从 `100644` 改为 `100755` 的用例，避免同时改变 blob）、C1 的摘要核对、
C1 的隐式重读删除、`materialized_unwatched` 的拒绝、P5 只删第 3 类根、P6 的 `-q` 判定和规则来源检查、
§4.2 决策表中的 hosted 前提和参数校验前提。
每个变异都必须让 §6.2 中至少一个测试失败；把变异与失败测试的对照表附进 PR。

### 6.4 真实镜像

1. 不再用探针。把实现后的代码挂进 12 个镜像，按**完整镜像摘要**（不是 `latest` 标签）固定镜像；容器以只读根文件系统运行，
   在容器内把 `/app` `cp -a` 到可写临时目录后跑 `capture_dependency_input`（它会移动目录），不执行 `git config --global`
   （用 `-c safe.directory=…`）。每题记录：镜像摘要、代码版本、每一步的退出状态、判定、`basis`、roots、manifest 摘要、
   P1 预期表中缺失和多出的位置数、全部 workspace 链接的核对结果。
2. 阶段 2 前，离线比较 meriyah、ink-grid、testem ×2 的任务镜像与 verifier 镜像的**完整依赖树摘要**，一致的生成批准记录
   （§3.3 规则 A 的资格证明来源）。
3. 每题一次手工 harbor trial，证据链按模式分两种存档：

```text
LH 题：  镜像摘要与源码版本 → 预检判定（status/reason_code） → capture.status / basis / roots / manifest 摘要
         → writer 材料化与清理 → 验证交接状态（§3.5 C1） → 实际启动的项目工具、解析位置、原始运行器输出
         → 检查结果与归因 → 最终选择、发布工作树、verifier reward
普通题：  镜像摘要与源码版本 → 预检判定 → lh.routed 事件 → 普通执行结果 → verifier reward
```

---

## 7. 风险

- **A 的信任基础较弱。** 依赖 harness 的资格证明和离线批准流程；批准流程本身出错时 A 发现不了。缓解：`basis` 和资格证明摘要
  写进 capture 记录和 `lh.finished`，aggregate 可按 basis 拆分。
- **A' 放宽 T7 和 `packageManager`。** 「没有 yarn 标记」可能误判（例如 yarn 以 `nodeLinker: node-modules` 安装后标记被删）。默认关闭。
- **P1 误拒合法布局。** peer、optional、平台包、bundled 依赖的处理容易出错。缓解：§6.1 的平台包和合法提升正例；
  旧布局按 §3.4 矩阵只记录不拒绝；镜像验证时候选题都要通过 P1。
- **pnpm store 名编码。** D 依赖对 pnpm 虚拟 store 目录名的推导（scope、peer 后缀、`virtualStoreDirMaxLength` 截断）；
  推导不了就 reject，optique 有可能因此在阶段 1 仍被拒。
- **验证包装只能用标准库。** C2 把解析放在捕获侧，验证侧只核对，但 `_hand_over` 的耗时仍会增加（quill 约 1440 个包）。
  需要在镜像上测量交接时间，写进 handoff 的 `seconds`。
- **体积。** `du -sb` 实测最大 781 MB（delegation，不启用）；启用候选中最大是 quill 约 681 MB。这不能直接证明通过资源检查：
  捕获按普通文件累计大小，还受 200,000 条目、8 MiB lock、16 MiB manifest 的上限（`dependency_environment.py:45-48`），
  v2 manifest 增加 `expected` 后更接近 16 MiB。每个验证 checkout 都要复制一份，磁盘余量要按并发检查数估算。
- **G7 未修时，候选题仍会有「执行了断言却被记成缺工具」的误判**，验收时不能把 `dependency_prerequisite` 字段当作
  「是否执行到断言」的最终事实，要看原始运行器输出（§8）。

## 8. 验收条件

**本设计是 #93 的部分修复，不能关闭原 issue。** issue 原验收要求 12 题全部 `ready`；本设计以阶段 1 的 4 题、阶段 2 的 4 题为目标，
A' 的 2 题取决于评审，eicrud 和 delegation 继续路由，在 issue 里单独跟踪。

**验收资格（回应 F6 与 rev 3 复审 5.3）：** 只有满足以下全部条件的检查结果，才能用来证明「依赖交接成功并执行到了真实断言」：
- 交接状态为 `materialized_watched`，且本次观测中 guard 始终可信、P5 的恢复都已确认；
- 该检查**完整的**变化集合中没有安装放置的文件（声明包的文件、`.bin` 项）或运行器文件的变化（新增、改动、删除都算，
  不论检查本身通过还是失败）；只有运行器缓存变化的可以（缓存单独记录）。资格要在包装进程内、`dependency_residue`
  截断之前计算（现在每类最多保留 20 条路径，`check_prerequisites.py:94、:665-666、:1281-1290`），作为一个布尔字段
  `acceptance_eligible` 和原因写进结果行，不能事后从截断的路径列表推断；
- 原始运行器输出中能看到测试框架启动并**实际执行了测试**（如 Jest 的 `Tests:` 汇总行且 total > 0、断言失败的期望值与实际值）；
  `Tests: 0 total` 不算（`tests/lh/test_verified_baseline_control.py:311-324` 是反例）。不以 `dependency_prerequisite` 或
  `verification_diagnosis` 的 `assertion_executed` 字段为准（G7 未修前它们可能错）。

**aggregate 的额外计数（非阻塞，阶段 0 一并实现）：** 没有派生检查的观测、启动后中止的观测、交接被拒绝的观测、
具备 / 不具备验收资格的检查，各自单独计数；`roots_count` 取 capture 记录中的 `roots` 长度。

| 阶段 | 条件 |
|---|---|
| 0 | §3.5 C1 状态表中每种「拒绝」都从第一条派生检查起生效；摘要只读一次、各消费方一致；路由时整条 JSONL 通过 `decode_jsonl`（含显式 request ID、截止已过、启动失败）；LH 运行的 `lh.finished` 中有 `dependency_capture`，各观测值齐全；参数错误和非 hosted 的请求不被路由；修改过的文件在 `SOURCE.json` 中哈希一致 |
| 1 | happy-dom ×2、quill、optique 在固定镜像摘要上 capture `ready`；验证交接 `materialized_watched`；每题至少一条检查具备上述验收资格。没达到的题如实记录原因，不强行接住 |
| 2 | 资格证明流程已建立；meriyah、ink-grid、testem ×2 同上，且 `basis=installed-record`；完整依赖树摘要的比较记录已存档 |
| 3 | 开关打开时 katex、sql-formatter 同上；默认关闭时它们被路由，且路由事件可见 |
| 全部 | 已支持的布局行为不变（§3.4 矩阵中有意收紧的项已在 PR 中列出）；§6 列出的已有测试全过（必须迁移的断言按 §6 修改）；新增正例、反例全过；每个变异至少让一个测试失败；eicrud：工作区一致性检查通过时被路由且 `status=unsafe`、`reason_code=install_drift`，不通过（例如子目录的磁盘 lock 不满足 §4.2 前提 4）时为 `inspection_failed` 并保持 LH，两种结果都如实记录；delegation 被路由且 `status=unsupported_layout`、`reason_code=npm_multi_root_independent` |
