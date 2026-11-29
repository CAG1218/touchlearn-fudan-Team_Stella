# Fix Report - 发布包里的安装脚本带 CRLF，服务器 bash 直接退出

## Bug 描述

双击 `release/deploy-remote-0.6.0.cmd` 升级云服务器时，第 1 步上传成功（4873 KB），
第 2 步在服务器上执行安装脚本时报错：

```
/root/install-update-060.sh: line 8: $'\r': command not found
: invalid option name
/root/install-update-060.sh: line 9: set: pipefail
```

脚本在第 8 行 `set -euo pipefail` 处中止，升级没有开始，线上仍是 0.4.0。

## 问题根因

`release/touchlearn-0.6.0.tar.gz` 是用 `git ls-files` 列出文件后直接 `tar -czf` 打的工作区内容。
本机 `core.autocrlf=true`，检出的 `deploy/install-update.sh` 在工作区是 CRLF；
而仓库里提交的 blob 是 LF（`.gitattributes` 的 `* text=auto eol=lf` 会在入库时归一化）。
两者经 git 归一化后内容一致，所以 `git status` 看不出修改，问题被掩盖了。

打包时取的是工作区字节，CRLF 被原样装进压缩包；服务器用 `tar -O` 取出后写成一个 CRLF 的
shell 脚本，bash 把每行末尾的 `\r` 当成命令的一部分，第一处多词命令 `set -euo pipefail`
就被拆错，`set -e` 随即退出。

## 尝试记录

### 尝试 1：只在服务器上加 `dos2unix`

- 结果：失败
- 原因：服务器不一定装了 `dos2unix`，而且每次重跑都要人工记得处理，问题仍在包里。

### 尝试 2：只在本地把工作区脚本转成 LF

- 结果：部分有效
- 原因：工作区能修好，但只要换一台机器、或再次 `git checkout`，`core.autocrlf=true` 又会写回 CRLF，
  下一次打包同样的坑会复发。

### 尝试 3：从 git 对象打包 + 部署时管道过滤

- 结果：成功
- 原因：`git archive HEAD` 直接输出 blob 内容，永远等于入库时的 LF，不受工作区换行设置影响；
  部署脚本再用 `sed 's/\r$//'` 兜一层，即使有人手工重打包成 CRLF 也不会炸。

## 最终方案

1. `release/touchlearn-0.6.0.tar.gz` 改为 `git archive --format=tar HEAD | gzip -n` 生成，
   包内 `deploy/install-update.sh` 为 LF（5513 字节，与 blob 一致）；
2. `release/deploy-remote-0.6.0.cmd` 第 29 行改为
   `tar -xzf ... -O deploy/install-update.sh | sed 's/\r$//' > /root/install-update-060.sh && bash -n ... && APP_DIR=...`，
   执行前先做语法检查，失败就停在原地，不会跑到一半再报错；
3. 工作区 `deploy/install-update.sh` 归一化为 LF，避免后续再次打包带入 CR；
4. 重新计算 sha256 并更新 `.sha256` 文件，推送 GitHub。

## 检查清单

- [x] 已对比 `git show HEAD:deploy/install-update.sh` 与工作区字节：blob 为 LF 5513 字节，工作区为 CRLF 5654 字节
- [x] 已确认包内副本：修复前 CRLF 5654 字节，修复后 LF 5513 字节
- [x] 已检查仓库内其余 `.sh` 文件：仅 `deploy/install-update.sh` 受影响
- [x] 已运行 `bash -n deploy/install-update.sh`：语法通过
- [x] 已核对 `install-update.sh` 仍含 7 处 `0.6.0` 硬校验
- [x] 已确认包内不含 `.env`，不含历史 `release/*.tar.gz`
- [x] 未改动 `11.8初赛材料`，未记录任何服务器口令

## 经验教训

- **在 Windows 上打包 Linux 脚本，不能直接 tar 工作区**：`core.autocrlf=true` 会让工作区与 blob 不一致，
  而 git 归一化又让这种不一致在 `status` 里隐身。跨平台交付一律用 `git archive`。
- **"本地能跑"不等于"远端能跑"**：同一个文件在两台机器上的字节不同，排查时要先比字节，不要先怀疑逻辑。
- **部署脚本要在执行前做语法检查**：`bash -n` 花不到一秒，能把这类问题拦在备份和重建之前。
