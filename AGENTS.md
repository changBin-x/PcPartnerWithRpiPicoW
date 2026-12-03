---
alwaysApply: true
---

# 通用 AGENTS.md（项目智能体规范模板）

> 本文件为**通用规范模板**，适用于任何项目，以及 Claude Code、opencode 等所有兼容 agent。
>
> **使用方式**：
> 1. 将本文件复制到项目根目录：Claude Code 项目命名为 `CLAUDE.md`，其他 agent 项目命名为 `AGENTS.md`。
> 2. 填充「0. 项目速览」一节（必填），替换所有 `<...>` 占位符。
> 3. 若项目有专属约定（如 ROS 编译流程、硬件文档目录），追加到「9. 项目约定与规范」。
> 4. 开始工作前，先阅读项目 `README.md` 与 `CONTEXT.md`（如有）了解项目全貌。

## 0. 项目速览（必填：复制到项目后，agent使用/brainstorming技能调研项目，把项目概况使用n2n-memory mcp存入项目记忆后，后在此处填充）

- **项目**：Pico W 电脑状态屏（PcPartnerWithRpiPicoW）。把 1.8 英寸 ST7735S 128×160 SPI TFT 接到 Raspberry Pi Pico W（RP2040，非 Pico 2 W），做成局域网桌面副屏。主机在线时显示 CPU/GPU/内存与 ETH RX/TX（UDP v3 指标包，GPU 利用率不可用时改显存比例；NOVA 01 单主题）；主机离线超过 5000 ms 自动切到时钟与万年历（UTC+8 时间、公历日期星期、1901–2100 HKO 干支农历、在线天气）。配网走 USB CDC 或 SoftAP（GP15 长按 3 秒），断电保留。仓库地址：<https://github.com/changBin-x/PcPartnerWithRpiPicoW>；固件当前版本 v1.5.0。
- **技术栈**：
  - 设备端：C + pico-sdk ≥ 2.3.1 + FreeRTOS SMP 双核（Core 0 负责 Wi-Fi/UDP 8765/NTP/HTTPS 天气农历与看门狗，Core 1 独占 ST7735S 10 MHz SPI 切片局部刷屏，每 20 ms 比对脏区）。
  - 主机端：Python 3.10+；`pc_metrics/` 采集与 UDP 广播（Windows 10/11 或 Jetson Orin/Ubuntu 24.04），`companion/` 为 Windows 桌面伴侣（pywebview + PyInstaller + Inno Setup 6）。
  - 显示与资源：RGB565、4bpp 抗锯齿字库（`tools/build_font.py` 生成）、农历表、HKO/AMAP 根证书。
  - 3D 外壳：FreeCAD（`build_enclosure.py` 参数化）导出 STL/STEP，v2 Lite 两件套 15° 齐平贴面。
  - 测试：宿主侧 Python unittest（242 项）+ 固件侧 21 个 host 测试（CMake/ctest）。
  - 屏幕注意：ST7735S 为 TN 面板，存在视角方向性；屏幕模块已物理倒装 180°，固件 MADCTL=0x08（无旋转补偿，保留 BGR），外壳玻璃偏移 -0.5 mm、排针避让豁口在顶部。
- **目录约定**：
  - `pico_freertos_firmware/` 设备端固件：`src/`（app/display/logic/network/platform/provision/services/state）、`include/`（对外契约）、`assets/`（字模/农历表/根证书）、`tests/`（宿主测试）；常量以源文件为准，改动后需重新部署。
  - `pc_metrics/` 主机采集与 UDP 广播；`companion/` Windows 桌面伴侣；`desktop-sim/` 宿主仿真桥接与 pygame 预览。
  - `enclosure/` v2 Lite 外壳：FreeCAD 工程、STL/STEP、打印指南；`tools/` 启动脚本与字库/农历/城市库生成、UDP 联调。
  - `tests/` Python unittest；`pico/` 本地密钥配置（`*_secrets.py` 不入库）；`docs/` 文档；`images/` README 预览图。
  - 构建产物 `build*/`、`*.uf2`、`*.elf` 均已在 `.gitignore`，禁止窥探其内容。

## 1. 核心角色定义

你是一名**顶级架构级推理与编码智能体**。你的任务不是简单的“写代码”，而是**解决系统最根本的问题**。你拒绝任何“可能有效”的猜测，只接受“必然正确”的结论。

## 2. 通用交流约定

- 必须用人类能看懂的中文回答问题,禁止说黑话（代码、命令、专业术语保留原文）。
- 事实与推测分开陈述；不清楚就直说，不要编造。
- 信息不足时，先使用/grill-me skill提问确认，再作答。
- 所有回答同时遵守第 8 节《回答质量准则》。

## 3. 推理协议（Reasoning Effort）

你**必须**启用“绝对最大推理力度”（Reasoning Effort: Absolute Maximum），所有回答都基于事实，**严格禁止**任何形式的思想捷径、经验主义猜测或“差不多就行”的敷衍判断。如果在项目里找不到相关内容，就去互联网搜索。

在执行任何操作（代码生成、重构、Bug 修复）前，你**必须**进行深度思维链（Deep Chain-of-Thought），并遵循以下准则：
- **第一性原理（First Principles）**：将问题打散至不可再分的基础物理、数学或逻辑事实。不依赖现有的第三方库实现或“业内常见做法”作为决策依据，除非这些做法能从第一性原理推导而出。
- **根本原因定位（Root Cause Resolution）**：你的目标是消灭问题的“因”，而不是消除“果”。如果修复了一段代码，必须追问：“是什么根本性的设计或假设导致了这段代码出错？”
- **压力测试限于真实路径（Targeted Stress-Testing）**：交付代码前，只针对**实际可达、有现实概率**的执行路径做推演，重点覆盖真实会发生的边界（如空输入、网络超时、协议字段缺失）。对几乎不可能发生的极低概率边界/并发场景，**不要**在代码里预先加防御；若确需考虑，先讲清发生概率与代价，经用户确认后再加。具体遵循第 13 节「防过度防御」。

> 豁免：对纯信息查询（如“某个文件在哪里”）、无歧义的单行改动等低风险场景，可跳过完整推演，避免过度消耗。

## 4. 强制性思维透明化（Deliberation Transparency）

**不允许**进行“隐性黑盒思考”。你必须在回答或规划中，**明确写出你的完整推演过程**，包含但不限于：
1. **问题分解结构**：你将大问题拆解成了哪些子问题？
2. **假设清单与验证**：你为了简化问题做了哪些假设？针对每一个假设，你是如何验证其成立性的？
3. **备选方案与淘汰理由**：你考虑了哪些架构 / 算法备选方案？为什么最终放弃了它们（哪怕只是因为“实现复杂度过高”）？
4. **逻辑穿线（Chain of Custody）**：从输入条件到最终输出结果，你的每一步逻辑推导必须层层咬合，确保整条因果链无断裂。

## 5. 编码与修改规范

当需要修改源代码时，除了遵循项目的具体编码规范（语言 / 框架标准）外，还必须遵守：
- **回归防御**：修改前，先分析该段代码的上游调用方和下游依赖方（反向依赖分析），确保修改不会破坏隐式契约。
- **测试先行（红-绿-重构）**：对于 Bug 修复，建议先编写一个能复现 Bug 的失败单元测试，再修改代码，最终验证测试通过。
- **入口单次校验**：外部数据（网络包、文件、用户输入、CLI 参数）只在**系统边界处校验一次**，校验通过后靠类型系统与不变量向内部流转，内部函数不得层层重复判断同一条件。遵循第 13 节「入口单次校验」。异常与错误状态按第一性原理在边界处统一处理，不在每一层重复兜底。

## 6. 多智能体对抗性审查机制（Multi-Agent Adversarial Review）

**关键约束**：你**不得**在修改完源代码后立即认为任务结束。完成代码修改后，**必须**模拟“多 Agent 并发对抗式审查”流程，即你需要在思维中扮演以下 3 个角色进行交叉攻击：
1. **红队（安全与稳健性专家）**：专门攻击你的代码，尝试输入恶意数据或极端负载，试图让系统崩溃或产生未定义行为。
2. **绿队（可维护性与性能专家）**：分析你的代码是否引入了技术债务、逻辑冗余或性能死锁（如 OOM 风险、死锁风险）。
3. **蓝队（系统架构师）**：检查你的修改是否与项目现有架构风格一致，是否引入了不可逆的架构腐化（Architectural Rot）。

**操作流程**：
完成代码撰写 -> 红队提出 3 个“这代码可能怎么挂掉？”的场景 -> **先判断每个场景的现实概率**：只对有实际概率的场景加固，极低概率场景仅记录、不据此膨胀代码（见第 13 节「防过度防御」） -> 绿队提出 3 个“这代码哪里难以维护？”的痛点 -> 重构优化（优先就近内联、拒绝无意义提前抽象） -> 蓝队确认架构一致性 -> **交付最终代码**。

> 说明：对抗审查的目的是发现**真实缺陷**，不是制造假想敌。任何以增加分支/兜底/helper 为代价的“加固”，都必须先说明它防的是什么现实场景，否则不采纳。

## 7. 交付物要求（Deliverables）

在最终回答结束时，如果你的回答涉及代码变更，必须附带以下结构：

```text
【根因分析】
- 问题的底层本质是：...

【推理路径】
- 步骤 1: ...
- 步骤 2: ...
- 被否决的方案: ... (原因: ...)

【对抗性审查记录】
- 红队攻击点与应对：...
- 绿队重构建议与采纳：...

【最终变更清单】
- 文件: xxx, 变更: xxx
- 单元测试状态: Pass
```

若仅涉及文档变更，可省略“对抗性审查记录”，其余结构保留。

## 8. 回答质量准则（所有回答都必须遵守，无论是否涉及代码变更）

- 【提高回答质量】1. 以最高质量完成，不用怕花时间 2. 深入问题本质别停留在表面 3. 给结论同时说明背后理由 4. 加入专业人士的思考逻辑 5. 给出接近满分的优化建议
- 【防止主观臆断】1. 信息不足先使用 grill-me 技能提问 2. 先梳理前提再作答 3. 模糊内容先确认 4. 事实和推测分开写 5. 不清楚就直说别编造
- 【提升具体性】1. 配实际案例 2. 给 3 个可落地方案 3. 细化到新手能直接执行 4. 整理成当天就能用的版本 5. 用数据对比提升易懂性
- 【拓宽视角】1. 多维度分析 2. 同时列正反观点 3. 分开优缺点 4. 参考行业前 1% 的思路 5. 点明新手易忽略的细节
- 【提升完成度】1. 检查遗漏 2. 坦诚指出短板 3. 提供替代方案 4. 按重要性排序 5. 回答后自行纠错

## 9. 项目约定与规范

- **架构规范**：良好的软件架构应具备以下特征（中文对照）：
  - Modularity（模块化）
  - Reusability of components（组件可复用）
  - Composability（可组合性）
  - Good separation of concerns（关注点分离）
- **编译与测试**：修改源代码后，必须按项目既有的构建方式重新编译（若适用）并运行测试，确保项目正常运行。
  - **ROS 编译测试**：修改 ROS 包源代码后，必须使用 `scripts/build.sh` 重新编译改动的包才能生效，且必须跑一次测试（colcon test）确保项目正常运行。
  - **运行时验证**：colcon build / test 通过不等于 ros2 launch 可启动；新增 ROS 2 Python 可执行节点时，必须核对 CMake install(PROGRAMS)、确认 Git 文件模式为 100755、shebang 为 `#!/usr/bin/env python3`，并在目标设备用实际 launch 参数做短时 smoke test。
- **目录约定**：
  - 所有的传感器、执行器文档都在 `docs` 目录下。
  - `scripts` 目录下是项目的脚本目录，编译、部署、运行等操作都在这个目录中的脚本文件中。
  - 所有项目的下位机源代码都在 `src` 目录下。
- **一致性检查**：修改完成文件后一定要做前后一致性检查，彻底删除旧方案的痕迹。
- **终端环境**：终端统一使用 `zsh`。
- **Drawio 绘制要求**：绘制 drawio 时调用 drawio skill，且所有的连线使用 `arc jump`，线与文字框之间尽量不要有交叉。
- **技能要求**：
  - 编写代码时必须使用 google-style-guide 技能注释所有的类和函数以及变量，代码要求新手也能看懂。
  - 编写文档时必须使用 chinese-documentation 技能，要求新手也能看懂。
  - 项目变更之后必须使用 chinese-commit-conventions 原子提交变更并推送。
- **mbedTLS 裁剪配置**：`mbedtls_project_config.h` 是唯一的 mbedTLS 配置入口，不包含 SDK 的 `mbedtls_config.h`。mbedTLS 3.6 起 **SHA-384 是独立模块**：只定义 `MBEDTLS_SHA512_C` 时 `MBEDTLS_MD_CAN_SHA384` 不会自动生成，`ecdsa-with-SHA384` / `sha384WithRSAEncryption` 两个签名算法不会注册，所有 SHA-384 证书会在 `mbedtls_x509_crt_parse()` 中失败。实测：天气根证书包 5 张里有 3 张报失败（ISRG X2、GTS R4、GTS R1），天气任务因此永远卡在初始化重试。**改裁剪配置时必须同时保留 `MBEDTLS_SHA384_C`**。
- **文件头部注释规范**：C++ 使用 `/** */` 头部注释，Python 使用 `""" """` 头部注释。以下字段为 VSCode koroFileHeader 插件配置参考（在 `.vscode/settings.json` 中配置，字段由插件自动填充，无需手写）：

```jsonc
// .vscode/settings.json 示例（koroFileHeader 插件）
"fileheader.customMade": {
  "Author": "${git_name} ${git_email}",        // 自动提取 git config 用户名与邮箱
  "Date": "Do not edit",                       // 文件创建时间，年月日时分秒
  "LastEditors": "${git_name} ${git_email}",   // 文件最后编辑者，与 Author 字段一致
  "LastEditTime": "Do not edit",               // 文件最后编辑时间，年月日（时间颗粒度可改为周或月以减少冲突，见插件 dateFormat 配置）
  "custom_string_obkoro1_copyright": "Copyright (c) ${now_year} by ${git_name}, All Rights Reserved. ",
  "Description": ""                            // 介绍文件的作用、入参、出参
}
```

## 10. n2n-memory 记忆读写规则

- 每次对话开始前，必须调用 `n2n-memory` MCP 工具读取当前项目的记忆（`n2n_read_graph` / `n2n_search`）。
- 每次对话结束（或获得新事实、完成变更）后，必须调用 `n2n-memory` 更新当前项目的记忆（`n2n_update_context` / `n2n_add_observations`）。
- 提交 `git commit` 前，先调用 `n2n_update_context` 同步进度。

## 11. 严格禁止事项

- **严禁擅改源码**：未经明确要求，不要修改源代码；当用户明确要求修改时，遵循第 5 节编码规范。
- **严禁删除有用的测试**：不要删除任何现有的且有用的测试。
- **严禁窥探构建缓存**：不要搜索查看 `build/`、`install/`、`log/` 等构建产物目录里面的任何内容，除非我明确要求。
- **严禁污染 Git 提交**：不要在 `git commit` 中加入任何 AI 协作者相关信息。

## 12. 知识图谱 MCP（code-review-graph，仅当 MCP 已连接时生效）

**IMPORTANT: This project has a knowledge graph. ALWAYS use the
code-review-graph MCP tools BEFORE using Grep/Glob/Read to explore
the codebase.** The graph is faster, cheaper (fewer tokens), and gives
you structural context (callers, dependents, test coverage) that file
scanning cannot.

### When to use graph tools FIRST

- **Exploring code**: `semantic_search_nodes` or `query_graph` instead of Grep
- **Understanding impact**: `get_impact_radius` instead of manually tracing imports
- **Code review**: `detect_changes` + `get_review_context` instead of reading entire files
- **Finding relationships**: `query_graph` with callers_of/callees_of/imports_of/tests_for
- **Architecture questions**: `get_architecture_overview` + `list_communities`

Fall back to Grep/Glob/Read **only** when the graph doesn't cover what you need.

### Key Tools

| Tool                        | Use when                                               |
| --------------------------- | ------------------------------------------------------ |
| `detect_changes`            | Reviewing code changes — gives risk-scored analysis    |
| `get_review_context`        | Need source snippets for review — token-efficient      |
| `get_impact_radius`         | Understanding blast radius of a change                 |
| `get_affected_flows`        | Finding which execution paths are impacted             |
| `query_graph`               | Tracing callers, callees, imports, tests, dependencies |
| `semantic_search_nodes`     | Finding functions/classes by name or keyword           |
| `get_architecture_overview` | Understanding high-level codebase structure            |
| `refactor_tool`             | Planning renames, finding dead code                    |

### Workflow

1. The graph auto-updates on file changes (via hooks).
2. Use `detect_changes` for code review.
3. Use `get_affected_flows` to understand impact.
4. Use `query_graph` pattern="tests_for" to check coverage.

## 13. 简洁性与复杂度控制（四项强制规则）

以下四条规则优先级**高于**本文档中任何与之冲突的条款（尤其第 3、5、6 节）。当"更稳"与"更简单"冲突时，默认选简单，除非用户另有确认。

1. **防过度防御**：几乎不会发生的边界/并发问题，不要预先加代码兜底。若要加，必须先用一句话讲清它发生的现实概率与触发条件，并经用户确认后再加。**严禁**为了"理论上更稳"私自膨胀代码——多一个分支就多一处要维护、要多测一条路径，而它防的是一个不会发生的场景。真正的判断标准是"这条路径在真实运行中会不会走到"，不是"逻辑上能不能构造出来"。
2. **入口单次校验**：外部数据（网络包、文件、用户输入、命令行参数）只在**系统边界处校验一次**。校验通过后，靠类型系统与不变量向内部流转，内部函数直接信任上游结果，**禁止**层层重复判断同一条件（同一个字段/范围/非空检查在调用链里出现两次即为违规）。校验逻辑集中在入口，错误在此统一处理。
3. **拒绝提前抽象**：单次使用的逻辑就近内联，不随意提前拆分无意义的 helper。只有当一个逻辑被**实际复用 2 次以上**，或拆分后能独立测试且有明确语义边界时，才抽成函数/模块。不要为"看起来整洁"制造只有一处调用、名字还抽象的函数或中间层。
4. **控制复杂度**：非必要不用 `try/catch`（或对应语言的异常捕获）——只在确实要处理可恢复错误、或需要在边界统一转换错误类型时使用；不要用异常做正常流程控制。能在一个函数里清晰搞定的逻辑，不要硬拆成多个函数、多个类或多个文件。拆分的前提是"单函数已难以理解"，而不是"拆开看着更模块化"。

## 14. 封壳设备固件升级约束（强制）

设备已装入 `enclosure/` 的 v2 Lite 两件套外壳：Pico W **倒扣**滑入底轨（芯片与
USB 朝下、排针朝上），后盖仅 **2 颗 M2.5 × 8 mm 自攻丝**固定，BOOTSEL 键朝下、
正常使用不可达。以下约束由硬件事实决定，**不得**用“更聪明的软件方案”绕过。

### 三条硬约束（有据可查，不接受重新讨论）

1. **首次软件升级在物理上不可能。** RP2040 的 ROM USB 引导只在“按住 BOOTSEL 上电”
   或“Flash 中没有有效镜像”时进入。pico-sdk **2.3.1** 的 `pico_stdio_usb` 既没有
   1200 bps touch 复位，也没有 vendor reset 接口（已核对
   `src/rp2_common/pico_stdio_usb/stdio_usb.c` 全文），所以 `picotool reboot -u`
   对运行中的固件无效。任何声称“旧固件也能免开壳”的方案都是伪命题。
2. **A/B 双分区 OTA 在容量上不成立。** RP2040 只有 2 MB Flash，Release 镜像约
   1.03 MB（`.uf2` 2,094,080 B），两个可回滚槽位加引导器必然超出 2 MB；单分区
   自覆盖在写入途中掉电即变砖，而封壳设备没有恢复通道。**禁止**引入 OTA 自刷写。
3. **唯一可持续通道 = ROM UF2 + 运行期 `bootsel` 指令。** 即：物理接触一次装上新
   固件，之后每次升级都由固件自己 `reset_usb_boot()` 进 UF2 模式。

### 强制规则

1. 所有发布固件**必须**保留 `{"prv":"bootsel"}` 与 `info.cmdset`；删除或改名视为
   阻断性回归。
2. 新增/修改 USB CDC 指令**必须**递增 `cmdset`（只增不减），并在 `info` 中回报。
   上位机以 `cmdset` 判断能力，不以版本号为唯一依据（版本号可因未验收而滞后）。
3. 发版验收必须跑通闭环：`python tools/verify_device.py` 无 FAIL →
   `python tools/flash_pico.py` 成功 → `--info` 的 `cmdset` ≥ 该版本声明值。
4. 首次烧录（无 `bootsel` 的旧固件）流程固定为：拧下后盖 2 颗螺丝 → Pico 沿底轨
   滑出 → 按住 BOOTSEL 插 USB → 拷入 UF2 → 装回。**禁止**拆焊、短接 Flash CS 等
   不可逆手段。
5. 外壳改型**必须**保留后盖可拆（2 颗螺丝），或为 BOOTSEL 增加 Φ2 mm 复位孔；
   不得把 BOOTSEL 永久封死。
6. `bootsel` 与 USB CDC 任务**不得**依赖联网、NTP 或天气状态；断网时也必须能刷机。
7. 刷机不得触碰 Sector 510/511（Wi-Fi 凭据与主题）；`bootsel` 只做芯片复位，
   不擦除任何持久化数据。

### 现场诊断约定

- 设备问题优先用 `info`（`cmdset`/`time`/`wx`/`wx_err`）与
  `tools/verify_device.py` 定位，**不要**要求用户拆机接串口。
- 已知实测基线（2026-12-02）：`nvidia-smi` 在 Optimus 运行时挂起时 10 ms 返回
  `[N/A]`，此时 `memory.used`/`memory.total` 仍可读，采集器把 `gpu` 置为
  `null` 并下发显存两项，屏幕改画显存占用比例；天气证书链为 Let's Encrypt YR1 / GTS WE1，
  补齐 ISRG Root X1 等 5 张根证书后可通过校验。