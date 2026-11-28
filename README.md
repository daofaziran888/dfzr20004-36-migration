# 内河航运调度中心

船东、船长和调度员共同编排航次计划、过闸排班与货物周转，按同一份运单完成从装港到卸港的全程跟踪。

这是一个前后端分离的管理平台：前端 Vue 3 + Vite + TypeScript，后端 FastAPI（Python）。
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
│   ├── app/routers/lock_queue_routes.py  过闸队号 SQLite 库接口
│   ├── app/services/<key>.py    每个模块独立领域逻辑
│   ├── app/services/lock_queue.py  过闸队号持久化、迁移与回执核定
│   ├── app/lock_queue_db.py     SQLite 连接与建表
│   ├── app/services/base.py     共享服务骨架
│   ├── app/store.py          内存数据仓库与示例数据
│   ├── data/legacy_lock_queue.json  旧内存队列导出（迁移数据源）
│   └── scripts/e2e_lock_queue.py   切换/重送/续号/重启端到端验收脚本
├── .gitignore
└── docker-compose.yml
```

## 过闸队号 SQLite 库

过闸排班的已发队号不再只存内存：服务启动时自动建 SQLite 库
（`backend/data/lock_queue.sqlite3`，可用环境变量 `LOCK_QUEUE_DB` 覆盖；
旧队列文件用 `LOCK_QUEUE_LEGACY` 覆盖），并把 `data/legacy_lock_queue.json`
里的旧队列一次性迁移进去。

- 已发队号、航次、船闸关联原样落库，迁移不重排、不补发；
- 无法识别或互相冲突的旧行进 `lock_queue_quarantine` 隔离表，原始 JSON 与原因可回查，且不占已发号；
- 申报以「航次 + 船闸」为幂等键，切换期间同一申报重送（含并发）只返回原回执，不会在两套队列各领一个号；
- 新号在事务内按已发最大序号续发，重启后仍可凭排班回执核定到原航次、船闸与航线。

接口前缀 `/api/lock-queue`：

| 接口 | 作用 |
| --- | --- |
| `GET /migration/status` | 迁移状态、已发号与隔离记录总览 |
| `POST /declare` | 申报过闸领号（同航次同船闸重送幂等） |
| `GET /receipt/verify?receipt_no= 或 queue_no=` | 凭回执/队号核定航线，追溯航次与船闸 |
| `GET /recovery` | 已发布队号恢复清单（区分迁移号与新发号） |
| `GET /quarantine` | 隔离旧行回查 |
| `GET /next-sequence` | 下一队号预览（不发号） |

端到端验收（真实启停 uvicorn 进程）：

```bash
cd backend
.venv/bin/python -I scripts/e2e_lock_queue.py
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
| 船舶登记 | `vessel` | 船舶 | 船名、船舶类型、载重吨位 |
| 船员调配 | `crew` | 船员 | 船员姓名、适任证书、在船职务 |
| 航线编排 | `route` | 航线 | 起点港、终点港、航程公里 |
| 航次计划 | `voyage` | 航次 | 航次编号、计划开航、预计到达 |
| 过闸排班 | `lock_booking` | 过闸申请 | 船闸名称、申请通过时间、排队序号 |
| 货物运单 | `cargo_manifest` | 运单 | 货物品名、托运重量、装货港 |
| 配载方案 | `load_plan` | 配载计划 | 装载顺序、舱位分配、稳性校验 |
| 燃油补给 | `fuel_supply` | 加油记录 | 油品标号、加油数量、补给港口 |
| 港口泊位 | `port_berth` | 泊位 | 泊位编号、靠泊能力、当前占用 |
| 水位监测 | `water_gauge` | 水位记录 | 监测站点、当前水位、警戒水位 |
| 气象预警 | `weather_alert` | 预警通知 | 预警类型、影响航段、预警等级 |
| 货损记录 | `cargo_damage` | 货损报告 | 货损品名、损毁程度、发现时间 |
| 船舶维保 | `maintenance` | 维保记录 | 维保项目、维保周期、上次维保日 |
| 规费结算 | `toll_fee` | 规费账单 | 费用类型、计费标准、应缴金额 |
| 航迹追踪 | `ais_track` | 位置报告 | 经度、纬度、航速节 |
| 航行事件 | `incident_log` | 事件日志 | 事件类型、发生航段、涉事船舶 |
| 卸货交接 | `discharge` | 卸货单 | 卸货港口、收货单位、实卸重量 |
| 禁限航管理 | `season_ban` | 禁限航令 | 禁航河段、禁航原因、开始时间 |

## 约定

- 全部模块共享`frontend/src/views/WorkbenchView.vue|tsx`和一套资源路由。
- 每个模块仍保留独立`backend/app/services/<模块>.py`；纯前端保留
  `frontend/src/domain/<模块>.ts`，负责各模块的业务逻辑。
- 列表接口统一返回 `{ items, total, page, size }`，动作接口统一返回 `{ ok, message }`。
- 状态流转只允许在 `app/services` 里改，路由层不做业务判断。

