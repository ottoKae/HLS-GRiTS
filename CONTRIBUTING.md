# Contributing and publication boundaries / 贡献与公开边界

## Public content / 可公开内容

Keep reusable source code, tests with synthetic inputs, portable example
configurations, the logo, the license, reviewed static figures and these user-facing documents:

| Document | Purpose / 用途 |
| --- | --- |
| [README.md](README.md) | English entry point / 英文入口 |
| [README.zh-CN.md](README.zh-CN.md) | Chinese entry point / 中文入口 |
| [CHANGELOG.md](CHANGELOG.md) | Release and migration notes / 版本与迁移说明 |
| [CLI reference](docs/cli_reference.md) | Commands and configuration / 命令与配置 |
| [Grid provenance](docs/provenance.md) | Data origin and compatibility / 数据来源与兼容边界 |
| This file / 本文件 | Contribution and publication rules / 贡献与公开规则 |

Technical documentation on a feature branch should describe that branch's
implementation. Keep license notices and source attribution intact.

公开内容包括可复用代码、合成输入测试、可移植示例、标志、许可证、经审核的静态图和上表文档。
功能分支的技术文档应与该分支实现一致；保留许可证和来源说明。

For figures based on public data, document the source, study window and
quality rules. Publish only the approved rendered images and their captions.
Keep source rasters, extracted arrays and processing logs private.

使用公开数据制图时，请注明数据来源、时空范围和质控规则。仅发布获准展示的成图和说明，
原始栅格、提取数组和计算日志保留在本地。

## Private material / 内部资料

- Keep implementation diaries, audit reports, raw logs, local experiment
  results, agent conversations, and backups outside this repository. An
  `archive/` folder committed to Git is still public.
- Use `configs/local/` for private runtime configuration. Use environment
  variables or your home-directory `.netrc` for Earthdata credentials.
- Do not commit personal email addresses, home directories, private hosts,
  passwords, tokens, cookies, private keys, or private study locations.
  Use relative paths and fictitious values in examples. Use your GitHub
  no-reply address for Git author and committer identities.
- Before sharing logs, screenshots, issues, or pull requests, remove local
  paths, account details and authenticated URLs. Ignoring a file does not
  sanitize its contents.

实施日记、审计报告、原始日志、实验结果、代理对话和备份在仓库外归档；
提交到 Git 的 `archive/` 仍会公开。本机配置放在 `configs/local/`；Earthdata
凭据使用环境变量或用户目录的 `.netrc`。示例只用相对路径与虚构值，Git
提交使用 GitHub no-reply 邮箱。公开日志、截图、Issue 和 PR 前也需脱敏。

## Before publishing / 发布前

Review `git diff --cached` and the files in both wheel and source archives.
The source archive has an explicit include list in `pyproject.toml`; add new
public documentation there when it needs to ship with the package.

Archive unique internal records privately before removing them from the public
tree. Delete obsolete duplicates and reproducible build output only after
checking that no unique evidence is lost. Do not blanket-ignore all Markdown.

发布前检查暂存区和 wheel／源码包实际内容。新增随包文档需更新
`pyproject.toml`。独有内部记录先在仓库外归档；确认无独有证据后，才删除
过时重复件或可再生成产物；不要把所有 Markdown 一律忽略。

Deleting a tracked file or adding `.gitignore` does not remove earlier commits,
tags, release assets, or pull-request references. Historical exposure needs a
separate reviewed cleanup. See [GitHub's removal guidance](https://docs.github.com/en/authentication/keeping-your-account-and-data-secure/removing-sensitive-data-from-a-repository).

删除文件或添加忽略规则不会清除历史提交、标签、发布附件或 PR 引用；
已公开的信息需单独审查和清理。发现实际凭据泄露时，先撤销或轮换凭据。
