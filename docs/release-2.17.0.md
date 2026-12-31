# Goldbach Proofs CLI 2.17.0

[工程制研究台预览](https://www.goldbach.tech/problems/?project=liuxiv&lang=zh) · [论文原文](https://jihaoliu.org/abs/2612.0205/)

新增 `project` 命令。查看论文与进度无需登录。使用绑定的 GitHub 账号加入后，可兼任架构者、开发者和审查者。用 `work` 查看 `actions`、`ready` 和 `review_queue`。每份公告及成果均须至少一个其他已加入账号批准最新提交。公告合入后才能认领，成果获批才进入 CI。预览中的项目仅可准备本地草稿。

Project commands show papers and progress. Join with a linked GitHub account to propose tasks, develop proofs and review others’ PRs. At least one other member must approve the latest revision before a proposal can be published or an implementation can enter CI. In preview, prepare local drafts only.

[GitHub Discussions](https://github.com/CGandGameEngineLearner/goldbach-proofs/discussions/15692) · `刘济豪研究台` + `工程制研究台`

Python 3.10+。下载 wheel 和 SHA256SUMS.txt，核对摘要后在下载目录执行。Download the wheel and verify its checksum before installing.

```sh
python -m pip install --no-index --no-deps --upgrade ./goldbach_proofs_cli-2.17.0-py3-none-any.whl
goldbach-cli project show liuxiv
goldbach-cli auth
goldbach-cli project join liuxiv
goldbach-cli project work liuxiv
goldbach-cli project heartbeat liuxiv
```

普通研究台保留原有任务、私密提交和审查流程。其他项目须由网站单独启用。

Existing task desks retain their standard commands and private submission flow. Project mode is enabled per desk.
