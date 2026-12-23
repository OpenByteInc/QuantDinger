# 翻译指南或改进语言支持

[任务索引](README_CN.md) · [English](i18n.md)

在已完成[开发环境配置](README_CN.md)的仓库根目录操作。可直接把下面的任务交给编程助手。

> 对比两份行情接入指南中的一个配置步骤。如有术语差异，修正它并检查本地链接。

1. 对照[英文行情接入指南](../architecture/CORE_SERVICES.md)和[中文版本](../architecture/CORE_SERVICES_CN.md)。保持 API 标识符、命令、示例数值和风险提示一致。
2. 修改根 README 时遵循[文档检查](../../scripts/check_docs.py)的约束。各语言的代码块、链接、锚点和标题层级需一致。逐项核对英文原文之后再更新 SHA-256 标记。
3. 应用文案要找到所属语言模块，如[组合消息](../../backend_api_python/app/services/portfolio_monitor_i18n.py)。保留占位符和回退规则。网页端与移动端界面翻译在各自仓库维护。

```sh
python scripts/contribute.py i18n --check
```

此命令只验证文档。应用文案另加带变量替换和缺失翻译回退的渲染测试。链接报错先核对源文件的相对路径。
