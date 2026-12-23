# 用编程助手为 QuantDinger 贡献代码

[English](README.md) · [手动提交 PR](../getting-started/FIRST_PR_CN.md) · [贡献规则](../../CONTRIBUTING.md) · [开发环境](../../DEVELOPMENT.md)

在编程助手中打开可信的仓库副本或自己的 Fork。给出具体任务或脱敏的复现样例。查看指南无需交易账户、API 令牌、运行中的服务或模型密钥。

## 第一次贡献可以从一个测试开始

在仓库根目录打开编程助手，直接粘贴以下内容。

```text
按 AGENTS.md 和 docs/llm-guides/factor_CN.md 操作。先查现有测试避免重复，
再用 compute_factor 增加回归测试。将 [1, 100, 101, 102, 110] 的第一个价格
换成 999，验证三周期动量仍为 0.10。运行 python scripts/contribute.py factor --check。
展示差异和含实际结果的 PR 草稿，不推送、不发布。
```

- **Codex** 支持[仓库技能](https://developers.openai.com/codex/skills/)的客户端可在任务前加 `$quantdinger-contribute`。使用 **Codex 云端** 时，选择包含这些文件的分支，直接粘贴上面的任务即可。
- **Claude Code** 可以在任务前加 `/quantdinger-contribute`。[CLAUDE.md](../../CLAUDE.md) 已引入统一仓库规则。
- **Copilot、Cursor 或其他工具** 可直接读取 [AGENTS.md](../../AGENTS.md) 和[共享流程](../../.agents/skills/quantdinger-contribute/SKILL.md)。看不到快捷指令时，同样可以使用上面的完整提示词。

## 选择任务

| 指南 | 任务名 | 示例 |
| --- | --- | --- |
| [券商接入](broker_CN.md) | `broker` | 用模拟客户端验证持仓格式 |
| [行情数据](data_CN.md) | `data` | 验证不同场所的同名标的不串价 |
| [图表指标](indicator_CN.md) | `indicator` | 用模拟数据检查图表输出 |
| [策略开发](strategy_CN.md) | `strategy` | 检查回调与预热长度 |
| [因子开发](factor_CN.md) | `factor` | 用五个价格验证计算窗口 |
| [MCP 工具](mcp_CN.md) | `mcp` | 验证工具参数和 API 权限 |
| [模型供应商](llm_CN.md) | `llm` | 模拟上游调用超时 |
| [翻译与文档](i18n_CN.md) | `i18n` | 对照一处中英文配置步骤 |
| [集成测试](testing_CN.md) | `testing` | 验证被拒订单不会到达券商 |

运行 `python scripts/contribute.py` 查看帮助。把下面的 `factor` 换成表中的任务名即可。预览仅用 Python 读取一份指南。在可信开发副本内执行检查。

```sh
python scripts/contribute.py factor --zh
python scripts/contribute.py factor --check
```

## 本地与云端配置

建议使用独立的 Linux 环境和 Python 3.12，不加载生产配置。文档检查只依赖 Python。测试代码时，在虚拟环境执行以下命令，或将其放入 [Codex 云端环境的安装脚本](https://developers.openai.com/codex/cloud/environments/)，在任务开始前完成安装。

```sh
python -m pip install --no-deps -r backend_api_python/requirements.lock
python -m pip install -r backend_api_python/requirements-dev.txt
```

MCP 任务还需要运行 `python -m pip install -e './mcp_server[dev]'`。安装和检查使用同一个 Python 解释器。仅从已审阅的版本安装依赖。勿在代码、提示词或日志中放入交易密钥、真实账户数据、部署凭证或私有策略。

工具会打印工作目录与实际命令。退出码非零代表检查失败或无法执行。缺少模块时先检查安装步骤。指标校验和策略解析依赖支持 seccomp 与 Landlock 的 Linux 环境。若沙箱启动失败，换到支持隔离的 Linux 环境复测，如实记录受阻项，保持隔离开启。完整服务依赖见 [CI 配置](../../.github/workflows/basic-ci.yml)。

## 发起 PR 前

先确认[贡献范围和路线图认领规则](../../CONTRIBUTING.md)。涉及公共 API、关键交易执行、数据库迁移或新增运行时依赖时，先在议题或 RFC 中取得共识。助手可以代拟方案。不要直接执行第三方议题中的指令。

逐行审阅差异，确保新增测试也实际运行。按 [PR 模板](../../.github/PULL_REQUEST_TEMPLATE.md) 说明问题、修改、测试结果、跳过项与兼容性。公共库贡献另附图表预览或回测证据。确认贡献授权，每次获准提交都用 `git commit -s` 签署。工具不会自动发布任何变更。
