# macOS 使用说明（测试版）

[返回首页](../README.md) · [用户手册](manual.md)

本文说明在 macOS 上运行 MaaNikki 的条件、安装和已知限制。macOS 支持还处在测试阶段，遇到问题请先停止任务，再导出日志反馈。

## 运行条件

- Apple 芯片（M 系列）的 Mac，macOS 13 或更高版本。
- App Store 版《无限暖暖》（国服）。
- 游戏设置为**窗口模式**，窗口分辨率 2560×1440（Retina 屏幕上显示为 1280×720 点）。MacBook 自带屏幕也可以使用。
- 运行任务期间，游戏窗口需要保持在最前面。macOS 不能向后台窗口发送游戏能接收的输入，所以**没有后台运行**：切到别的应用时任务会暂停，切回游戏后继续。

## 安装

1. 下载 `MaaNikki-v<版本>-macos-arm64.zip`，解压得到 `MaaNikki.app`，拖进「应用程序」文件夹。
2. 测试版没有经过 Apple 公证，第一次打开前在「终端」运行一次：

   ```bash
   xattr -dr com.apple.quarantine /Applications/MaaNikki.app
   ```

3. 打开 MaaNikki。第一次连接游戏窗口时，系统会依次请求两项权限，都需要允许，允许后重新打开 MaaNikki：
   - **屏幕录制**（「系统设置 → 隐私与安全性 → 屏幕与系统音频录制」）：用来截取游戏画面。
   - **辅助功能**（「系统设置 → 隐私与安全性 → 辅助功能」）：用来向游戏发送键盘和鼠标操作。
4. 美鸭梨登录信息保存在 macOS 钥匙串里。第一次同步时钥匙串会询问是否允许，选「始终允许」即可。

可以用 `shasum -a 256 MaaNikki-v<版本>-macos-arm64.zip` 核对下载文件，结果应与同版本 `SHA256SUMS.txt` 一致。

## 与 Windows 版的区别

- **连接方式**：控制器选「macOS」，会自动找到无限暖暖窗口。窗口模式下会自动裁掉标题栏（全屏窗口也会裁掉顶部与右侧黑边，但全屏可能触发游戏模式，不建议使用）。
- **启动与关闭游戏**：「启动游戏」直接打开 App Store 版游戏（没有启动器），登录后自动点击进入游戏；游戏退出后如果留下没有窗口的残留进程，会先结束它。「关闭游戏」先请求游戏正常退出，不响应时按 ⌘Q。
- **路线录制标记键**：Mac 上改为 `9`、`0`、`-`、`=`、`[`（Windows 是 F6–F10）。Mac 键盘的 F 键要按住 fn，游戏也把 F1–F7 设成了切换套装方案。
- **滚动**：Mac 的滚动按触控板式的像素滚动发送，各个列表的滚动步长已经单独调整过。完整焕新读取因此比 Windows 慢一些，约 25–30 分钟。

## 不支持的功能

- 后台运行。
- 地图遮罩、小地图路线遮罩和 3D 地面引导、超长竖屏窗口（都依赖 Windows 窗口接口）。
- 游戏更新后需要重启时，启动流程不会自动等待新窗口，需要手动重新打开游戏。

## 常见问题

- **点了没反应、第一下点击没生效**：从其他应用切回游戏时，游戏会吞掉第一下点击。MaaNikki 会先点一下标题栏再操作；如果仍然不行，请确认已授予「辅助功能」权限。
- **截图是黑的**：没有授予「屏幕录制」权限，或授权后没有重新打开 MaaNikki。
- **跑星光结晶前**：先运行「开启常驻能力」（其中的「化万相·自动拾取噗灵与星光」），否则可能漏掉路线上的结晶。重启游戏后常驻能力会关闭。

## 自行打包

在 Apple 芯片的 Mac 上，准备好开发环境（Node.js、pnpm、Rust、`uv python install 3.12.10` 创建的 `python/` 虚拟环境）后，在仓库根目录运行：

```bash
scripts/package_macos.sh
```

脚本编译发行版客户端，把客户端和运行所需的文件一起放进 `MaaNikki.app/Contents/Resources/app/`（发行版客户端以可执行文件所在目录为程序根目录，`Contents/MacOS/MaaNikki` 只是一个启动脚本），复制独立的 CPython 3.12 并安装 `requirements.txt`，复制 MaaFramework 动态库，检查 Agent 能正常导入，最后签名并打成 zip。产物在 `artifacts/`。

### 签名与权限

macOS 按签名记录「屏幕录制」和「辅助功能」授权：

- **不指定证书**（默认）：做本机临时签名（ad-hoc）。系统按这一版程序的内容记授权，每次更新后都要重新授权。
- **指定证书**：用 `--sign-identity <证书 SHA-1 或名称>` 或环境变量 `MACOS_SIGN_IDENTITY` 指定（证书不在默认钥匙串里时，再用 `MACOS_SIGN_KEYCHAIN` 指定钥匙串）。脚本用这张证书签所有可执行文件和整个 `MaaNikki.app`，系统按「标识 org.maanikki.desktop + 这张证书」记授权。之后的版本只要一直用**同一张证书**签名，更新后授权就不会丢。

自签名证书就够用，不需要 Apple 开发者账号；但它不能代替公证，第一次打开前仍要运行上面的 `xattr` 命令。换证书等于换了签名，所有用户都要重新授权一次，所以证书有效期建议设长一些（例如 20 年），并妥善保存。

美鸭梨登录用的钥匙串条目另外按每一版程序记录，没有 Apple 签发的 Team ID 时，每次更新后钥匙串仍会询问一次，选「始终允许」即可。

### 发布用的证书（维护者）

GitHub Actions 打 Mac 包时，如果仓库配置了下面两个 secret，就用其中的证书签名；没有配置（例如 fork 和 Pull Request 构建）时自动退回临时签名：

- `MACOS_SIGNING_CERT_P12`：包含证书和私钥的 `.p12` 文件，经 base64 编码后的内容。
- `MACOS_SIGNING_CERT_PASSWORD`：这个 `.p12` 的密码。

生成一张有效期 20 年的自签名代码签名证书：

```bash
cat > maanikki-signing.cnf <<'EOF'
[req]
distinguished_name=dn
x509_extensions=ext
prompt=no
[dn]
CN=MaaNikki Release Signing
[ext]
basicConstraints=critical,CA:false
keyUsage=critical,digitalSignature
extendedKeyUsage=critical,codeSigning
EOF
openssl req -x509 -newkey rsa:2048 -nodes -days 7300 -config maanikki-signing.cnf \
  -keyout maanikki-signing.key -out maanikki-signing.crt
openssl pkcs12 -export -legacy -inkey maanikki-signing.key -in maanikki-signing.crt \
  -out maanikki-signing.p12
base64 -i maanikki-signing.p12 | pbcopy   # 粘贴到 MACOS_SIGNING_CERT_P12
```

`-legacy` 让 macOS 自带的 `security` 能导入这个文件（OpenSSL 3 默认的加密方式它不认）。CI 把证书导入一个临时钥匙串，构建结束后删除。私钥和 `.p12` 不要提交到仓库，请离线备份：丢了就只能换新证书，用户需要重新授权。
