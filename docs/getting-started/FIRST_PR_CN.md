# 手动提交第一个 QuantDinger PR

[English](FIRST_PR.md) · [贡献规则](../../CONTRIBUTING.md) · [开发环境](../../DEVELOPMENT.md)

修正文档只需 GitHub 账号、Git、Python 3.12 和编辑器。全程无需 AI 助手、模型密钥、交易账户或启动后台服务。

## 1. 选一个小改动

可以从错别字、失效链接或跟着做却无法复现的步骤开始。例如，对照[英文](FIRST_RUN.md)和[中文](FIRST_RUN_CN.md)首次运行指南，发现差异后修正一处。先搜一下现有 Issue 和 PR，避免重复。

路线图任务需先按[贡献规则](../../CONTRIBUTING.md)认领并等待维护者确认。涉及公共 API、关键交易执行、数据库迁移或新增运行时依赖时，先通过 Issue 或 RFC 确认范围。

## 2. Fork 仓库并创建分支

在 GitHub 上 [Fork QuantDinger](https://github.com/OpenByteInc/QuantDinger/fork)。把下面的 `YOUR-USERNAME` 替换成自己的 GitHub 用户名，从已同步到最新版本的 `main` 创建分支。

```sh
git clone https://github.com/YOUR-USERNAME/QuantDinger.git
cd QuantDinger
git switch -c docs/first-run-fix
```

## 3. 修改并验证

在编辑器中修正文档，保持中英文内容一致。在仓库根目录运行文档检查并查看改动。

```sh
python scripts/check_docs.py
git diff --check
git diff
```

检查应正常退出。若提示链接失效，核对文件名、大小写和相对于当前文档的路径。再按修改后的说明实际操作一遍。

如果修改代码，按[测试指南](TESTING.md)安装依赖并运行相关测试。例如修改因子后，在 `backend_api_python/` 目录运行 `python -m pytest tests/test_factor_registry.py -q`。[公共库贡献](../../library/README.md)还需提供验证材料，指标附图表预览，策略附编译和回测结果。

## 4. 签署提交并发起 PR

只暂存自己改过的文件，按实际情况调整示例路径和提交说明。检查暂存差异，确保没有密钥或隐私数据。每次提交都用 `-s` 完成 [DCO 签署](../../CONTRIBUTING.md#developer-certificate-of-origin)。

```sh
git add -- docs/getting-started/FIRST_RUN.md docs/getting-started/FIRST_RUN_CN.md
git diff --cached
git commit -s -m "docs: clarify the first-run instructions"
git log -1 --format=%B
```

推送前确认日志中有 `Signed-off-by:`，再推送到自己的 Fork。

```sh
git push -u origin docs/first-run-fix
```

在 GitHub 点击 **Compare & pull request**，从自己 Fork 的分支向 **OpenByteInc/QuantDinger → main** 发起 PR。按 [PR 模板](../../.github/PULL_REQUEST_TEMPLATE.md)说明问题、修改、验证命令、结果和跳过项。收到审查意见后，继续向同一分支推送已签署的修改。

也可以选择 [AI 辅助开发](../llm-guides/README_CN.md)。两种方式的测试、签署和人工审查要求一致。
