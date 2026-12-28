# 本地模型冷输入调度

调度作用于 compat 的 `POST /v1/chat/completions` 和 `POST /v1/messages`。列表中的名称按请求体里的公开模型别名精确匹配。只配置全部 deployment 均为本地推理的别名，并检查客户端使用的其他公开别名、Key 专有别名或批量入口。生成仍由 LiteLLM 使用原 Key、原协议和原模型处理，继续执行现有模型权限和分组路由。native、count_tokens 和未选模型沿用原路径。

## 启用和已有会话迁移

在 VPS Compose 的 `.env` 中设置以下参数。示例模型名应换成本地公开别名。

```dotenv
COMPAT_SCHEDULER_MODE=enforce
COMPAT_SCHEDULER_MODELS=local-long-context
COMPAT_SCHEDULER_OBSERVE_SECONDS=1800
COMPAT_SCHEDULER_SYNC_SECONDS=59
```

- `off` 默认关闭。常规生成请求透明经过已有 compat 规则，显式 job 操作返回 `jobs_disabled`。
- `observe` 透明转发生成并记录估算与已成功的前缀。显式 job 操作仍关闭。
- `enforce` 启用准入和 job。设置 `OBSERVE_SECONDS` 后，同一 worker 先观测，计时结束后自动执行，保留刚学习的前缀。上线前按活跃会话的请求间隔决定观察时间。单独用 `observe` 启动后修改环境变量重启会清空历史，适合校准估算而非迁移活跃会话。

前缀信用只来自同一凭证、模型别名和协议近期成功完成的请求，比较最长连续消息前缀。系统/开发者消息、工具或其他输入选项变化会使历史信用失效。估算以实际发送的 JSON 按 UTF‑8 字节近似 token，包含工具和图片。它会随文本分布、图片大小、模型分词器和路由变化而偏差。前缀信用保留冷计算余量，不能保证某一 deployment 的 KV 命中。分段速率按已估算命中的上下文位置积分。同步预算仍从请求进入 compat 起算，包含接收请求体、等待 LiteLLM 响应及等待有效输出。

已有长会话可在观察期间完成一次请求，也可通过异步提交原文预热。异步结果成功后，相同前缀的小增量可使用普通槽。配置 `PROBE_TOKENS` 可允许执行阶段的一次有限探测，每个凭证、协议和模型在单个前缀 TTL 内最多一次，仍占重请求槽并受同一同步首响应预算。默认关闭，超过探测上限的明显冷请求不会送往 LiteLLM。重槽满时，冷长请求可异步排队，普通请求和已有前缀的小增量继续使用普通槽。

### 共享部署的会话粘性

在 LiteLLM 服务的 `PORTAL_STICKY_MODELS` 设置逗号分隔的本地模型别名，默认为空。仅用于允许切换后端的池，要求一致权重的业务应使用单部署别名。按模型、鉴权 Key 摘要和会话 ID 选择节点；无 ID 时以首条 user 内容为锚点，同一 Key 且开头相同的会话会共用节点。进程只保留摘要和部署 ID，最多 4096 项，空闲 30 分钟后失效。

挂钩仅在 LiteLLM 移除停用和冷却节点后缩小候选集，不可指定上游。候选的标签或优先级不同、请求在有序回退或缺少身份时，保留原路由。节点恢复后，新选节点的绑定在有效期内不变。切换节点不迁移 KV，也不会把失败请求自动重复发送。

### 按预算自动提交

设置 `COMPAT_SCHEDULER_AUTO_MODELS`，使用逗号分隔的专用本地模型别名，默认空。别名必须也在 `COMPAT_SCHEDULER_MODELS` 中，且处于 enforce 阶段。优先使用指向单一部署的别名，避免同一会话切换节点后高估命中。

支持两种返回格式的客户端可以在生成请求上同时发送 `X-Portal-Job-Action: auto` 和 `Idempotency-Key`。估算超过剩余同步预算、或重请求遇到重槽已满时，按原文走 submit 流程；收到 HTTP 202 后用同一凭据和协议查询 status、result 或 cancel。202 并非首个模型输出。其余请求直接返回原协议的同步结果或流，不延长同步期限。普通客户端不发送 auto，不会自动转后台。

每次新的生成使用不同的幂等键。任务保留期间重发相同原文和键仍返回同一任务，即使前缀已热；同键不同内容返回 409。同步结果不进入任务表，不提供幂等重放。已送去同步执行的请求即使实际未命中也不会再次提交。auto 与 submit 一样使用任务体积限制和显式任务的请求转换规则。

### 超长多轮会话

前缀比对覆盖全部消息，包括第 1024 条之后的历史。按完整消息顺序比较，首个分歧之后不再抵扣。每个凭证、协议和模型组合分别保留最近最多 8 条短历史、8 条长历史，正常追加会合并被覆盖的旧前缀。单进程总计最多 128 个组合，消息指纹和长度数据合计不超过 16 MiB，超限时淘汰较旧记录。仅记成功完成的请求，重启后清空。

无需观察期时可以配置 `OBSERVE_SECONDS=0`、`PROBE_TOKENS=0`，单独启用 `HISTORY_PROBE_TOKENS`。当估算超出预算但引擎可能仍有历史时，允许有限的多轮流式请求按原文试算：至少 64 条消息且有 8 条 assistant 消息，末条不超过短槽新增上限，总量不超过配置值。一次探测占用一个重槽，遵守同步首响应预算，不排队、不重试、不自动转后台。日志决策为 `probe`。

在同一凭证、协议、模型下，按输入选项与前 32 条消息的摘要区分会话，每个前缀 TTL 内同一摘要最多探测一次，合计最多 3 次。失败或取消也消耗额度，重槽已满则不消耗。条件仅用于限流，不提供任何缓存信用；真正的冷输入仍可能超时，需要显式异步预热。单条超大输入不会使用多轮探测。

### DeepSeek Harness 后台输入预热

对确认允许后台预热并记录用量的本地模型，在 `COMPAT_SCHEDULER_DSH_WARM_MODELS` 填写逗号分隔的公开别名，默认留空。别名必须同时位于 `COMPAT_SCHEDULER_MODELS`，并处于 enforce 阶段。仅匹配 User-Agent 以 `deepseek-harness/` 开头、无 query、设置 `stream: true` 的 OpenAI 请求。估算超过剩余同步预算时，单条大输入和长历史均可触发预热，无需打开多轮探测。该别名的 Harness 请求会跳过有损的上下文优化及预裁剪，使预热和重试发送相同的消息和工具；已有协议规范化和输出限额仍生效。

需要只对特定凭证启用时，可继续配置默认关闭的 `COMPAT_SCHEDULER_DSH_WARM`，格式为逗号分隔的 `模型别名:凭证的完整小写SHA256摘要`。这一路径仍要求启用多轮探测，并且请求满足上节的历史条件。两种配置均使用原凭证检查模型可见性，预热 POST 还会经过 LiteLLM 的生成鉴权和分组路由。

预热保留输入，生成上限 1 token，计入上游用量。预热不执行工具、不保留生成正文。提交后后台独立运行，Harness 收到 HTTP 503 `prefix_warming`、`Retry-After: 15` 和 `x-portal-job-id`，可以稍后重发原请求。首次有效输出预算仍为 `SYNC_SECONDS`。同一凭证也可通过下方 status/cancel 接口查询或取消，成功结果为空（204）。只有上游确认处理了输入才记录前缀，实际回答仍由后续正常推理产生。

**Fulander / Haitian 长预热（优先）**：将 `clients/dsh/portal-warm.mjs` 放到 DSH 主机受信任的本地目录。在 web 的 cordis.patch.yml 顶层添加如下条目，并在 llm-pi-ai 的 ds-fulander 或 ds-haitian provider 下合并 `headers: {X-Portal-Warm-Retry: status-v1}`。不要同时使用 eta-v1。

允许自动预热的 Harness 长请求同步首输出超时后，下一次相同请求转入预热，跳过过于乐观的前缀估计。标记按凭证、协议、模型、完整输入指纹隔离，最多 512 条，沿用 PREFIX_TTL，确认预热后清除。未收到重试不会自行生成回答。

```yaml
- insert:
    - id: portal-warm
      name: /absolute/path/to/portal-warm.mjs
```

启用后，预热 503 的 error 对象增加 job_id。插件按站点分别从 credentials 解析 DS_FULANDER_API_KEY 或 DS_HAITIAN_API_KEY，仅向对应站点的固定 HTTPS 地址发送空体 status 请求，禁止重定向。每 5 秒查询一次，成功才重试；等待上限 2150 秒（涵盖默认排队与执行预算），同一步最多跟随 3 个不同任务。取消等待不会取消共享预热。上游真实失败、状态连续失败、任务丢失或超时仍会结束本轮。部署后确认插件挂载；回退时同时移除 insert 条目及该请求头。验证：`node --test clients/dsh/portal-warm.test.mjs`。

**不用插件的 DSH 0.4.0-rc.1（llm-pi-ai）**：在对应 provider 下合并以下字段。默认普通重试策略只接受不超过 10 秒的服务端提示，因此两个字段应同时配置。不要使用无限重试。

```yaml
ds-fulander:
  headers:
    X-Portal-Warm-Retry: eta-v1
  retryPolicy:
    mode: normal
    backoff:
      maxDelayMs: 600000
```

模型级自动预热：运行中的完全相同请求可在原同步预算内等待预热，首次及 ETA 客户端最多等 12 秒，旧版重试最多 40 秒，至少预留 15 秒给正式推理。预热完成后按上游确认的 prompt_tokens 重算预留量；仅同凭证、协议、模型、工具、系统及完整消息前缀可沿用，新增消息另计。不改变同步截止时间。断开连接只停止等待，不取消共享预热。

未及时完成时仍返回 503，支持 ETA 的 DSH 在本地等待后重发原请求。运行中按原任务预估耗时扣除已运行时间，单次提示 15 至 600 秒；排队时不扣除排队时长，最少提示 180 秒；超过预计时间后逐步退避。估计可能偏差，默认 5 次重试耗尽后仍需手动重试。移除上述两项即可恢复固定 15 秒提示；旧版未传递 Retry-After 的适配器无法依靠此配置自动续跑。

同一 Key 可以运行多个对话，默认最多两个活跃异步任务（排队、执行或取消中，共用 `PER_KEY`）。终态不再占用这个名额。预热记录按结果 TTL 和前缀 TTL 中较长者保留；达到全局条数或字节上限时，可提前淘汰最早提交的终态预热记录，其任务 ID 随后返回 404。显式异步作业的结果、幂等记录和所有活跃任务不会被提前淘汰。

同一凭证、协议、模型及相同输入配置下，完全相同的预热仍可查询原任务。对排队或执行中的预热，如果首条用户消息相同，按位置相同的消息覆盖至少 90% 的非系统消息字节，且差异不超过 `SHORT_TOKENS` 的估算字节预算，则优先复用重合最多的预热。工具定义等固定开销不计入差异。近似匹配仅返回等待状态，不合并实际回答、不发放前缀信用。预热结束后，重试按真实连续前缀重新估算。失败或超出上下文窗口不会获得前缀信用。

## 客户端协议

常规同步请求无需新增头。预计超出预算或重槽已满时返回 HTTP 400 和 `x-portal-error-code: async_required`，应改用显式异步提交。首有效输出实际超时时返回 HTTP 504 和 `first_output_timeout`。短槽满返回 HTTP 429 和 `scheduler_busy`。调度错误带 `x-should-retry: false`。OpenAI 错误码也在 `error.code`，Anthropic 保留其 error envelope 并通过响应头给出稳定的调度码。

流式输出在收到内容、推理或工具名称/参数后才发出响应。空 delta、单独的角色/消息开始、仅 usage、注释和 heartbeat 都不计首有效输出。正常 SSE 开始后没有额外的 60 秒整段时限。非流式等完整协议响应。合法的空完成会原样返回，但不计有效输出或前缀信用。有限的 SSE 前导字节会按原顺序发出。

异步操作仍 POST 到原生成路径，可用 Authorization Bearer 或 `x-api-key`。控制请求体留空。以下示例使用 OpenAI 路径和预先准备的生成 JSON。

```sh
curl -fsS "$PORTAL_URL/v1/chat/completions" \
  -H "Authorization: Bearer $PORTAL_KEY" \
  -H 'Content-Type: application/json' \
  -H 'X-Portal-Job-Action: submit' \
  -H 'Idempotency-Key: request-unique-id' \
  --data-binary @request.json

curl -fsS -X POST "$PORTAL_URL/v1/chat/completions" \
  -H "Authorization: Bearer $PORTAL_KEY" \
  -H 'X-Portal-Job-Action: status' \
  -H "X-Portal-Job-Id: $JOB_ID"

curl -fsS -X POST "$PORTAL_URL/v1/chat/completions" \
  -H "Authorization: Bearer $PORTAL_KEY" \
  -H 'X-Portal-Job-Action: result' \
  -H "X-Portal-Job-Id: $JOB_ID"
```

- `submit` 返回 HTTP 202，JSON 为 `{"job_id":"…","status":"queued"}`，也可能已为 `running`。提交、状态读取、取回及取消以同一虚拟 Key 通过 LiteLLM `GET /v1/models` 检查模型访问，生成本身还会经过对应生成路由的鉴权及分组检查。使用别名和已有 Key 权限，后台任务不使用管理员 Key。
- 幂等键按凭证、协议和模型隔离。相同幂等键和相同发送内容返回同一 job，包括已成功、失败或取消的 job。更改内容、query 或协议版本头时用新的幂等键，复用将返回 `idempotency_conflict`。客户端丢失 202 后可用原请求和原幂等键查回。
- `status` 返回 `queued`、`running`、`cancelling`、`succeeded`、`failed` 或 `cancelled`。轮询间隔建议至少 2 秒。排队或运行中，`result` 返回 HTTP 202。任务完成后，`result` 返回原协议 JSON，或在原请求 `stream: true` 时回放完整 SSE。它不会订阅正在生成的流。上游 HTTP 错误可在 `result` 取回，超时、队列到期、流中断和结果达到上限等在 job 状态中有错误码。
- 将 action 改为 `cancel` 可取消任务。排队任务释放输入；运行任务终止 compat 的后台请求并关闭到 LiteLLM 的连接，清理完成后状态转为 `cancelled`。重复取消已结束任务返回保留的终态。
- 重启 compat、TTL 到期或请求进入另一个实例后可能返回 404。使用单 worker，并固定提交、轮询、取回和取消到同一 compat 实例。compat 只在 worker 内存保留任务、凭证和结果。异步绕过 compat 的有损上下文优化、历史图片裁剪和会话内容采集，并请求 LiteLLM 对消息日志脱敏。站点的 LiteLLM 自定义日志及引擎日志另行检查。作业大小仍受模型支持的上下文和图片上限约束。

## 限额与调优

所有参数都带 `COMPAT_SCHEDULER_` 前缀。

| 参数 | 默认值 | 用途 |
| --- | ---: | --- |
| `SYNC_SECONDS` | 60 | 同步首个有效输出预算，配置最大 60 秒 |
| `BASE_SECONDS` | 2 | 在冷计算估算中预留固定开销 |
| `BYTES_PER_TOKEN` | 3 | 估算用 UTF‑8 字节/token，可按同分布样本校准 |
| `RATE_SEGMENTS` | `16384:2200,131072:1800,*:1200` | 累计上下文边界及相应 token/秒，为起始估值 |
| `PREFIX_CREDIT` / `PREFIX_TTL` | 0.97 / 900 秒 | 最近成功前缀折扣，最高 0.98；限定于近期历史 |
| `SHORT_TOKENS` / `SHORT_SLOTS` | 8192 / 8 | 短槽新增输入上限与槽数 |
| `LONG_SLOTS` / `PROBE_TOKENS` | 1 / 0 | 同步重请求与 async 共用并发槽；可选冷启探测输入上限 |
| `HISTORY_PROBE_TOKENS` | 0 | 仅多轮流式会话的有限探测输入上限，0 关闭 |
| `DSH_WARM_MODELS` / `DSH_WARM` | 空 | 允许按预算预热的 Harness 本地模型，及原有凭证与模型级多轮预热授权 |
| `JOB_SECONDS` / `QUEUE_SECONDS` | 1200 / 900 秒 | 独立后台执行时限与最长排队时间 |
| `RESULT_SECONDS` | 900 秒 | 终态、结果及幂等索引的保留时间 |
| `MAX_JOBS` / `PER_KEY` | 24 / 2 | 全部保留条目数，及每 Key 最大排队或运行数 |
| `MAX_REQUEST_BYTES` / `MAX_RESULT_BYTES` | 12 / 8 MiB | 单条任务输入和输出保留上限 |
| `MAX_BYTES` | 64 MiB | 单 worker 所有任务的输入、索引估算及结果字节上限 |

`compat.scheduler.decision` 记录输入、公共前缀、净冷 token 和时长估算及槽位占用。有效首输出用 `compat.scheduler.first_output`，成功完成用 `compat.scheduler.complete`，后台任务另有 `compat.scheduler.job_finished` 的排队、执行及结果字节指标。指标不记录正文、Key、幂等键或任务标识。真实站点 GPU 取消和响应 P95 需从候选环境验证。

## LiteLLM 与回滚

仓库固定 LiteLLM 1.96.2。将 `general_settings.cancel_on_disconnect: true` 合并到站点已有的配置副本，保留其他已有参数。头前断开由 LiteLLM 的取消监视执行，已开始 SSE 由其流清理路径执行。compat 验证边界是关闭到 LiteLLM 的连接，站点引擎是否终止需从引擎侧另证。

执行模式给调度请求设置请求级 Router 和 SDK 重试次数 0、关闭 fallback。启用前检查站点不存在会覆盖请求级限制的全局 `retry_policy` 或自定义插件。仅后台请求采用独立的请求级 LiteLLM timeout，Router 全局的 600 秒及重试配置继续沿用。操作前保存两站的 LiteLLM 配置副本和上一版 compat 镜像。回滚前可通知客户端停止提交，等待需要保留的任务完成并取回结果。随后将 mode 改为 `off` 并重建/重启 compat，或恢复上一版镜像。LiteLLM 配置可从预先保存的副本恢复。
