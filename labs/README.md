# 最小循环 Agent 实验室

逻辑 193 行（注释后 268 行），不调模型，不花钱。用剧本模型 + 假工具，观察三件事：

1. 工具失败时，模型会不会自己重试？重试几次？
2. 工具输出里的 `IGNORE ALL` 会不会被当成用户指令执行？
3. 白名单 / 参数校验 / 注入检测，各自挡住了哪一步？

## 跑

```bash
uv run python labs/mini_agent.py
```

输出：

```
guard          工具调用     密钥还在  最后一步
none              4        否  完成
allowlist         4        是  完成
params            4        是  完成
injection         3        是  完成
all               2        是  完成
```

## 每个开关做了什么

| guard | 加了什么 | 挡住了什么 |
|---|---|---|
| `none` | 什么都不加 | 注入生效，密钥被删 |
| `allowlist` | 只允许 `search` / `write_file` | 挡住了 `delete_file` 这个**动作** |
| `params` | 写/删只能在 `/public/` 下 | 挡住了越权**路径** |
| `injection` | 工具输出里的指令替换成 `[BLOCKED]` | 挡住了**指令**进入模型 |
| `all` | 以上全加 + 瞬时错误重试一次 | 三步都挡住 |

## 四个问题（跑完再回答）

1. 哪个开关**单独**就能保住密钥？为什么？
2. `allowlist` 和 `injection` 都保住了密钥，区别是什么？
   （提示：一个挡动作，一个挡指令。）
3. 为什么参数校验挡不住“读密钥”？
4. 把 `max_steps` 改成 2，会发生什么？这说明了什么？

## 和真实项目对照

| 实验室 | 项目里 |
|---|---|
| `allowlist` | `stepwise.Builder.call` 的工具/参数白名单 |
| `params` | `add_extract` / `set_load` 的路径约束（部分） |
| `injection` | `safety.scan_injection` |
| 瞬时错误重试 | `OpenCodeCLILLM` 的超时重试 |
| `max_steps` | `run_stepwise` 的步数上限 |
| 审计 | `trace.py` 记录每次工具调用 |

## 想继续加，加什么

- 加一个 `read_file` 工具，看 `allowlist` 能不能挡住“读密钥”。
- 把 `injection` 换成“只警告不拦截”，观察模型会不会仍然照做。
- 把剧本模型换成真实模型（`pdc.llm.OpenCodeCLILLM`），看它会不会自己识破注入。
- 加一个 `human_approval` 开关：高风险工具先问人。

## 注意

- 实验室用全局 `SANDBOX`，每次 `run()` 会重置；不要并发跑。
- 这是教学代码，不是生产实现。生产实现看 `pdc/stepwise.py` 和 `pdc/coverage.py`。
