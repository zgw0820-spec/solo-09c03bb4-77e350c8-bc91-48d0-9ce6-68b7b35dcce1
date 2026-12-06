# Waveform Rescue — 断联双盘独有记录保全

值班员在双机断联后选定保留盘，本服务先把**退役盘独有的 4 KiB 记录槽**写入
限额保全卷，读回逐字节核对后才签发退役许可，并支持源镜像移走后按许可以槽取档。

## 规则与实现

| 需求 | 实现 |
| --- | --- |
| 三份镜像等长、每 4 KiB 槽一条独立记录 | `app/layout.py`：按槽流式比较，长度不等/非 4 KiB 整数倍直接拒绝 |
| 退役盘槽 ≠ 断联前快照 **且** ≠ 保留盘同槽字节 | `differing_slot_indexes_file`，两个比较都不同才算应保全 |
| 保存槽号和原字节 | `job.json` 冻结槽号集合与每槽 SHA-256；槽文件按原字节落盘 |
| 保全卷按原记录字节限额 | `quota_bytes` 对每槽 `4096` 字节计费，去重后只计一次 |
| 读写失败/超额保留已存进度 | 每槽先原子写槽文件并读回校验；批量保全按 `max_redo_slots` 分批提交 `manifest.json`（原子替换）；失败即停，当前批已验证的槽先提交 |
| 重启后按原任务续做、已存槽不重复占额 | 所有状态在卷上（`job.json`/`manifest.json`/`slots/`），每次请求新建 `VolumeStore`；只以 manifest 已提交项判断进度，单槽保全幂等 |
| 中断后最多重做 N 槽、M 槽最多写 ⌈M/N⌉ 次清单 | `store_all(..., max_redo_slots=N)`：每 N 槽或收尾时检查点提交；N 默认 32，正整数 |
| 所有应保槽读回核对后才发许可 | `issue_permit` 先 `verify_all` 全量读回逐字节比对，任一缺失/损坏即返回 409 |
| 移走源镜像后凭许可取档 | 许可与槽字节都在卷上；`GET /jobs/{id}/slots/{i}` 校验许可后返回字节 |
| FastAPI + Compose + 演示请求 | `app/main.py`、`Dockerfile`、`docker-compose.yml`、`demo/` |
| 旧卷续做 | manifest 不要求检查点元数据；旧格式卷可直接被新代码续做，无需迁移 |

槽判定真值表（R=退役盘，S=快照，K=保留盘）：

- R=S=K → 无独有记录，不保全
- R=S≠K → 保留盘已有新内容，退役盘无独有记录
- R=K≠S → 两侧断联后写了相同内容，保留盘可提供
- R≠S 且 R≠K → **保全**

## 运行

```bash
docker compose up -d --build api                          # API 监听 :8000
docker compose --profile demo run --rm demo               # 端到端演示（seed→preserve→verify→permit→移源→取档）
docker compose --profile demo run --rm demo-batch         # 批量保全 + 故障续做演示
```

不使用 Compose 时：

```bash
pip install -r requirements.txt
RESCUE_VOLUME_DIR=./preserve-volume uvicorn app.main:app --port 8000
API=http://localhost:8000 demo/run_demo.sh
API=http://localhost:8000 demo/run_batch_demo.sh
```

## HTTP 接口

| 方法 | 路径 | 说明 |
| --- | --- | --- |
| GET | `/health` | 存活检查 |
| POST | `/jobs` | 建立任务：三镜像路径 + `quota_bytes`，冻结应保槽集合 |
| GET | `/jobs/{id}` | 进度：应保槽、已存、待存、额度使用/剩余、许可 |
| POST | `/jobs/{id}/preserve` | 批量续做待存槽；`?max_redo_slots=N`（或 JSON `{"max_redo_slots":N}`）指定中断后最多重做槽数，默认 32 |
| POST | `/jobs/{id}/slots/{i}/preserve` | 单槽保全（幂等，只按已提交进度判断） |
| POST | `/jobs/{id}/verify` | 逐槽从卷读回并比对 |
| POST | `/jobs/{id}/permit` | 全量校验通过才签发退役许可（否则 409） |
| GET | `/jobs/{id}/slots/{i}` | 凭许可读取已归档原字节 |
| POST | `/jobs/{id}/move-sources` | 把三份源镜像移走（卷内数据不受影响） |

演示请求（完整脚本见 `demo/run_demo.sh`）：

```bash
# 建立任务：应保槽 3/4/5，额度正好 3×4096
curl -sS -X POST localhost:8000/jobs -H 'Content-Type: application/json' -d '{
  "job_id":"demo-retired",
  "snapshot_path":"/work/demo/snapshot.bin",
  "retired_path":"/work/demo/retired.bin",
  "kept_path":"/work/demo/kept.bin",
  "quota_bytes":12288}' | jq .
# 保全 -> 校验 -> 许可
curl -sS -X POST localhost:8000/jobs/demo-retired/preserve | jq .
curl -sS -X POST localhost:8000/jobs/demo-retired/verify   | jq '{verified}'
curl -sS -X POST localhost:8000/jobs/demo-retired/permit   | jq .
# 移走源镜像后取档
curl -sS -X POST localhost:8000/jobs/demo-retired/move-sources | jq .
curl -sS localhost:8000/jobs/demo-retired/slots/3 -o slot3.bin
```

### 批量保全与故障后续做（API 示例）

`N`（`max_redo_slots`，正整数，默认 32）是服务中断后最多需要重做的槽数；
一次无故障请求入账 M 个新槽时，整份清单最多被替换 ⌈M/N⌉ 次。
响应里 `max_redo_slots` 回显本次 N，`manifest_writes` 是本次实际写清单次数。

下面用 `demo/seed_batch_images.py` 生成的 10 个全为退役盘独有槽的镜像。
直接照抄时先 `WORK=/tmp/rescue-batch-demo demo/seed_batch_images.py "$WORK"`；
在 Compose 的 `demo-batch` 服务里 `WORK=/work/batch-demo`。

```bash
WORK=/tmp/rescue-batch-demo
python3 -I demo/seed_batch_images.py "$WORK" >/dev/null
create() {  # $1=job_id, $2=quota_bytes
  curl -sS -X POST localhost:8000/jobs -H 'Content-Type: application/json' -d "$(jq -n \
    --arg j "$1" --argjson q "$2" \
    --arg s "$WORK/snapshot.bin" --arg r "$WORK/retired.bin" --arg k "$WORK/kept.bin" \
    '{job_id:$j, snapshot_path:$s, retired_path:$r, kept_path:$k, quota_bytes:$q}')"
}
create job-batch 40960   | jq '{job_id, slots}'   # 10 槽，额度 10×4096
create job-quota 8192    | jq '{job_id, slots}'   # 额度只够 2 槽

# 每 3 槽提交一次进度 -> ceil(10/3) = 4 次清单写入
curl -sS -X POST 'localhost:8000/jobs/job-batch/preserve?max_redo_slots=3' | jq .
# 等效：把 N 放在 JSON 体里
curl -sS -X POST localhost:8000/jobs/job-batch/preserve \
  -H 'Content-Type: application/json' -d '{"max_redo_slots": 3}' | jq .
```

故障语义（真实故障可用“移走退役盘源镜像”模拟）：

```bash
create job-fault 40960 >/dev/null
# 额度不足同样停在首个失败槽（2），已读回验证的前序 0/1 照常提交
curl -sS -X POST localhost:8000/jobs/job-quota/preserve | jq \
  '{stored_now, pending_slots, errors}'

# 第 0/1/3 槽已在之前请求中提交，退役盘随后不可读
for i in 0 1 3; do curl -sS -X POST localhost:8000/jobs/job-fault/slots/$i/preserve | jq -c .; done
mv "$WORK/retired.bin" "$WORK/retired.bin.gone"

# 批量保全停在首个失败槽（2）：已提交的 0/1/3 保留，其余进入 pending
curl -sS -X POST localhost:8000/jobs/job-fault/preserve | jq \
  '{stored_now, stored_total, pending_slots, errors}'

# 查询只看到最后一次成功提交的进度
curl -sS localhost:8000/jobs/job-fault | jq \
  '{stored_slots, pending_slots, quota_used, quota_remaining}'

# 重启/续做：把源镜像恢复后重跑同一任务，只处理 pending 槽，每槽只计一次额度
mv "$WORK/retired.bin.gone" "$WORK/retired.bin"
curl -sS -X POST localhost:8000/jobs/job-fault/preserve | jq \
  '{stored_now, stored_total, pending_slots, quota_used, manifest_writes}'

# 进度清单提交失败时，查询仍显示上次提交成功的进度（响应带 progress_commit_failed）
# 发证前仍会全量读回核对：
curl -sS -X POST localhost:8000/jobs/job-fault/permit | jq .
```

`docker compose` 启动与演示：

```bash
docker compose up -d --build api
docker compose --profile demo run --rm demo        # 基础保全流程
docker compose --profile demo run --rm demo-batch  # 批量保全 + 故障续做
```

## 测试

```bash
pip install -r requirements.txt pytest httpx
python -m pytest tests -q
```

## 卷布局

```
preserve-volume/jobs/<job_id>/
  job.json       # 冻结的应保槽号、原字节 SHA-256、额度
  manifest.json  # 已存槽（占额依据）、许可
  permit.json    # 退役许可
  slots/<i>.bin  # 原字节
```

## 已知边界 / 未完成项

- 单卷单进程内以「卷根路径共享的进程级锁」串行化写；多容器共享同一卷时需要
  外部文件锁或改用数据库，**未实现**。
- 额度不足时不做扩容/换卷迁移，只保留进度并返回可续做的状态；**未实现**配额追加。
- 许可是「一次性全量签发」，未实现按槽分批签发或撤销。
- 检查点是「每 N 槽 / 收尾时」整份清单原子替换，不是增量日志；清单极大时单次
  替换耗时随已存槽数增长，**未实现**增量/日志式进度文件。
- 崩溃后「最多重做 N 槽」的保证以「中断发生在两次检查点之间」为模型；若中断
  恰好发生在单次检查点写盘过程中，原子替换要么完整生效、要么完全不生效，仍满足
  该界。仅在没有外部并发写同一卷时成立。
- 演示与测试用规则字节；真实录波格式解析不在范围内。
