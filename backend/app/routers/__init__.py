"""业务路由汇总：所有模块共用一套资源路由，由领域服务完成分派。"""
from __future__ import annotations

from app.routers import lock_queue_routes, pipeline_routes, resource

# 固定前缀路由先注册，避免被资源路由 /api/{module} 动态抢先匹配。
ROUTERS = [lock_queue_routes, resource, pipeline_routes]
