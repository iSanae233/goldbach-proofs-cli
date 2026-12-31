# Goldbach Proofs CLI 2.17.1

修复本地预检误拒含 `_root_.closure` 的官方证明和反证模板。请保留入口文件中完整的定理名、题面换行、缩进和 `:= by`，只编辑证明。若曾重排签名，请从新取的模板恢复签名并保留自己的证明。

证明正文、辅助文件和注释中的 `_root_` 仍会被拦截。提交文件的字节、摘要计算和目标校验不变。服务器仍独立核验提交。

Local preflight now accepts `_root_.closure` in the exact official prove or refute declaration. Keep the full theorem name, spacing, line breaks and `:= by` from the template. If you reformatted the declaration, restore it from a fresh template and keep your proof.

The restriction on `_root_` still applies to proof bodies, helper files and comments. Upload bytes, checksums and target validation are unchanged. Server checks remain independent.

Python 3.10+。下载 wheel 和 `SHA256SUMS.txt` 并核对摘要后执行。Verify the wheel against `SHA256SUMS.txt` before installing.

```sh
python -m pip install --no-index --no-deps --upgrade ./goldbach_proofs_cli-2.17.1-py3-none-any.whl
goldbach-cli --version
```
