"""业务路由汇总：所有模块共用一套资源路由，外加跨模块API路由。"""
from __future__ import annotations

from app.routers import allocation
from app.routers import resource
from app.routers import cross_module

# allocation 含 /api/allocation/<固定段> 的查询路由，必须排在资源路由
# （/api/{module}/{entry_id} 动态匹配）之前注册，否则固定路径会被动态路径吞掉。
ROUTERS = [allocation, resource, cross_module]

# Export resource router for backward compatibility
router = resource.router
