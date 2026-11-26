# 参与贡献

欢迎 Issue 和 PR！

---

## 提交前

1. **先翻 [docs/TROUBLESHOOTING.md](docs/TROUBLESHOOTING.md)**
   那里面记录了我们踩过的所有坑，大概率你的问题已经有答案

2. **确认没有提交敏感信息**

   ```powershell
   git diff --cached | Select-String 'sk-[A-Za-z0-9]{20,}|@icloud\.com|C:\\Users\\'
   ```

   任何账号、cookie、csrf、代理密码、个人路径都不允许出现。

3. **代码能跑**

   ```powershell
   python -c "import ast; ast.parse(open('proto_gateway2.py',encoding='utf-8').read())"
   node --check refresh_csrf.mjs
   ```

---

## PR 要求

- 一个 PR 只做一件事
- 说明**为什么**要改，不只是改了什么
- 涉及协议/行为的改动，附上验证方法和实际输出
- 新增踩坑经验 → 直接加到 `docs/TROUBLESHOOTING.md`，这是最有价值的 PR

---

## Issue 模板

### Bug 报告

```markdown
**现象**
（贴实际输出，脱敏后）

**期望**
...

**环境**
- OS: Windows 11 / Ubuntu 24.04
- Python: 3.11.x
- Node: 20.x
- 网关版本: git commit

**复现步骤**
1.
2.
3.

**已经排除**
- [ ] 翻过 TROUBLESHOOTING.md
- [ ] 单号能跑通，多号才出问题
- [ ] 换过账号/代理
```

**脱敏要求**：

- 邮箱 → `user***@example.com`
- accountId → 前 4 位 + `****`
- csrf → 前 4 位 + `****`
- cookies → 只留名字
- 代理 → 只留 host:port

### 功能请求

说清**使用场景**，而不是只说要什么功能。

---

## 方向性想法（欢迎认领）

1. **OAuth 路线替代 cookie**
   [magpie-aws-quick](https://github.com/httpdone/magpie-aws-quick) 用
   Quick 桌面端的本地 outpost 拿 `id_token` + refresh_token，
   完全绕开 cookie 抓取。这是最值得做的方向。

2. **工具规格按会话缓存**
   每轮省约 5,600 tokens，但需要按 `conv_sig` 记账（见 TROUBLESHOOTING 1.4）。

3. **跨平台**
   当前大量 Windows 特定代码（`tasklist` / PowerShell）。
   改成 `psutil` + 纯 Python 就能跑 Linux。

4. **限流预测**
   现在是「撞了才知道」，可以根据历史用量提前避开。

5. **Docker 化**
   目前要手动装 Playwright + Node。

---

## 代码风格

- Python：PEP 8，中文注释可以
- JS：无分号风格不强制，但同一文件内保持一致
- 注释写**为什么**，不写**是什么**

---

## 讨论

开 Issue 就行，不用急。