"""业务路由汇总：所有模块共用一套资源路由，由领域服务完成分派。"""
from __future__ import annotations

from app.routers import business, migration, resource

# 迁移路由必须先于资源路由注册，否则 /api/migration/* 会被 /api/{module} 动态段抢占。
ROUTERS = [migration, resource, business]
