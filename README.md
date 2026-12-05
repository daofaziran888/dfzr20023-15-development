# 海洋牧场监测管理平台

养殖企业登记养殖区、记录水质检测与投喂数据，追踪鱼苗投放到收获的全周期。

界面使用 Vue 3 + Vite + TypeScript，服务使用 FastAPI（Python）。
两边各自独立启动，前端 dev server 已关掉自动打开页面，启动后按终端打印的地址手工打开。

## 目录结构

```text
.
├── frontend/                 Vue 3 + Vite + TypeScript 前端
│   ├── src/views/WorkbenchView.vue|tsx  全部模块共享工作台
│   ├── src/data/modules.ts              18个业务模块配置
│   ├── src/api/              统一请求封装
│   └── vite.config.ts        dev server 配置（open: false）
├── backend/                  FastAPI（Python） 后端
│   ├── app/routers/resource.py  通用查询/导出/登记/动作接口
│   ├── app/services/<key>.py    每个模块独立领域逻辑
│   ├── app/services/base.py     共享服务骨架
│   └── app/store.py          内存数据仓库与示例数据
├── .gitignore
└── docker-compose.yml
```

## 启动

### 后端

```bash
cd backend
python3 -m venv .venv && .venv/bin/pip install -r requirements.txt
./run.sh
```

健康检查：`curl http://127.0.0.1:8000/api/health`

### 前端

```bash
cd frontend
npm ci
npm run dev
```

前端默认监听 `http://127.0.0.1:5173/`，dev server 不会自动打开浏览器，
需要自己访问。`/api` 由 vite 代理到后端 `http://127.0.0.1:8000`。

## 业务模块

| 模块 | 目录 | 业务对象 | 主要字段 |
| --- | --- | --- | --- |
| 养殖区登记 | `aquafarm` | 养殖区 | 海域编号、养殖品种、投放密度 |
| 水质检测 | `water_test` | 水质记录 | 监测点位、pH值、溶解氧 |
| 投喂记录 | `feed_log` | 投喂批次 | 饲料类型、投喂量、投喂时间 |
| 鱼苗投放 | `fry_batch` | 鱼苗批次 | 鱼苗品种、投放数量、来源苗场 |
| 收获批次 | `harvest` | 收获批次 | 收获日期、养殖区、出塘规格 |
| 设备维护 | `equip_maint` | 养殖设备 | 设备名称、安装位置、型号 |
| 疫病防治 | `disease_ctrl` | 防治记录 | 养殖区、病症描述、用药名称 |
| 环境观测 | `env_observe` | 环境数据 | 观测日期、气温、海风等级 |
| 人员排班 | `schedule` | 值班记录 | 值班日期、值班人员、负责区域 |
| 销售合同 | `sale_contract` | 销售合同 | 合同编号、收购商、品种 |
| 船只调度 | `ship_schedule` | 作业船只 | 船名、船号、作业类型 |
| 环境评估 | `env_assess` | 评估报告 | 评估日期、评估区域、评估指标 |
| 溯源链 | `trace_link` | 溯源码 | 产品批次、溯源码、养殖区 |
| 巡塘记录 | `patrol` | 巡塘日志 | 巡塘日期、巡塘区域、异常现象 |
| 饲料采购 | `feed_purchase` | 采购记录 | 采购日期、供应商、饲料类型 |
| 质量检测 | `quality` | 质检报告 | 检测日期、检测批次、检测项目 |
| 证照管理 | `certificate` | 资质证照 | 证照名称、发证机关、有效期 |
| 亲本管理 | `parent_fish` | 亲本档案 | 亲本编号、品种、来源 |
| 成本核算 | `cost_calc` | 成本科目 | 科目名称、费用类型、金额 |
| 合规检查 | `audit_check` | 检查记录 | 检查日期、检查部门、检查内容 |

## 约定

- 全部模块共享`frontend/src/views/WorkbenchView.vue|tsx`和一套资源路由。
- 各模块的校验和状态流转位于对应的服务文件中。
- 列表接口统一返回 `{ items, total, page, size }`，动作接口统一返回 `{ ok, message }`。
- 状态流转只允许在 `app/services` 里改，路由层不做业务判断。

## 跨合同配货（H8 / S1 / S2 / S3 冲突场景）

销售合同页之外，新增了一条跨模块配货链路：仓库按合同编号**批量确认合同分配**，
系统签发**分项分配签收回执**（返回每条合同的实际可签重量），分配结果同步到
**收获待发台账**；收购商凭与合同/收购商绑定的签收凭据**逐条签收**，
收获工作台再凭签收凭据**确认出库/装车**（同一回执允许分多车）。

标准场景数据（后端启动即幂等播种）：收获批次 `H8 = 900kg`；合同
`S1=500kg`（厦门水产集团）、`S2=400kg`（福州远洋渔业）、`S3=100kg`
（上海水产批发）。当 S3 先占到 100kg 时，S1 全额 500、S2 实际可签 300、
缺口 100；工作台的「核对同一笔重量归属」会明确这 300kg 此刻是
`reserved`（仍归 S2 可先出）还是 `returned`（已释放/改约退回余量池可重配）。

关键不变量（均有自动化断言）：

- 批次重量恒等式 `已出库 + 已签收待装车 + 已分配待签收 + 可配余量 = 批次总量`，
  查询接口与台账实际扣减逐项一致；
- 所有写事务 `BEGIN IMMEDIATE` + 进程内锁 + `(批次,合同)` 有效分项防重 +
  幂等键 `client_ref`/凭据号/装车单号唯一约束，并发提交不会让一个合同消耗两次余量、
  总量永不超卖；
- 签收凭据与合同↔收购商对应关系绑定，S2 的证明不能替 S1 签收；
- 回执丢失后的重发/重放只补发副本，已签收的 S1 500kg 不重复核销，
  S2 未签数量可在原回执上继续办理；
- 释放/整笔改约只动**未签收**重量，已签收/已出库量绝不会因批量中后续合同失败
  而被并回可售余量；S2 的 100kg 缺口可整笔改约到 H9 等后续批次。

### 入口与接口

- 前端：侧边栏「跨合同配货」（`/allocation`，`frontend/src/views/AllocationView.vue`）；
  收获批次页（`/harvest`）头部新增「跨合同配货 · 确认出库」按钮，带 `?batch=H8` 直达。
- 后端路由前缀 `/api/allocation`（注册在通用资源路由之前，避免动态路径吞掉固定路径）：
  `GET /state`、`GET /batches/{code}`、`GET /contracts/{code}`、
  `GET /loading-check?batch_code=H8&contract_code=S2`、
  `POST /batch-confirm`（体：`{batch_code, client_ref?, items:[{contract_code, requested_kg}]}`）、
  `POST /receipts/{receipt_no}/sign`、`POST /receipts/{receipt_no}/resend`、
  `POST /submissions/{id}/resend`、`POST /shipments`、
  `POST /items/{id}/release`、`POST /contracts/{code}/reschedule`、
  `POST /scenario/load`（一键载入冲突局面）、`POST /admin/reset`。
- 领域逻辑与重量台账：`backend/app/services/allocation.py`（独立 sqlite 表，
  与平台 `modules` JSON 仓库共用同一个 `WORKBENCH_DB` 文件），
  并把配货摘要投影回 `harvest` 模块的 H8 记录。

### 验证

```bash
# 后端全量测试（基线 22 条 + 配货场景 14 条，含并发与绑定断言）
cd backend && .venv/bin/python -m pytest tests/ -q

# 真实 uvicorn + 多线程 HTTP 的端到端叙事核验（自动起停服务、临时数据库）
cd backend && .venv/bin/python scripts/verify_allocation.py

# 前端类型检查与构建
cd frontend && npm run build
```

也可以启动前后端后，在「跨合同配货」页点击「载入 H8 冲突场景」手工走查：
签收 S1/S2 → 分车装车 S2 的 300kg → 核对归属 → S2 缺口整笔改约；
或重置后演示「释放 300kg → 归属变为已退回 → 重新分配给 S4」。
