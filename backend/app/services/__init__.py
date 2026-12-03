"""领域服务注册表：通用资源路由按模块 key 分派到独立业务服务。"""
from __future__ import annotations

from app.services.base import BaseModuleService
from app.services.shipment import ShipmentService
from app.services.carrier import CarrierService
from app.services.bid import BidService
from app.services.match import MatchService
from app.services.dispatch import DispatchService
from app.services.waybill import WaybillService
from app.services.tracking import TrackingService
from app.services.receipt import ReceiptService
from app.services.incident import IncidentService
from app.services.settlement import SettlementService
from app.services.rating import RatingService
from app.services.route import RouteService
from app.services.cargo_audit import CargoAuditService
from app.services.insurance import InsuranceService
from app.services.contract_ship import ContractShipService
from app.services.return_goods import ReturnGoodsService
from app.services.performance import PerformanceService
from app.services.urge import UrgeService
from app.services.arrival_proof import ArrivalProofService

SERVICES: dict[str, BaseModuleService] = {
    "shipment": ShipmentService(),
    "carrier": CarrierService(),
    "bid": BidService(),
    "match": MatchService(),
    "dispatch": DispatchService(),
    "waybill": WaybillService(),
    "tracking": TrackingService(),
    "receipt": ReceiptService(),
    "incident": IncidentService(),
    "settlement": SettlementService(),
    "rating": RatingService(),
    "route": RouteService(),
    "cargo_audit": CargoAuditService(),
    "insurance": InsuranceService(),
    "contract_ship": ContractShipService(),
    "return_goods": ReturnGoodsService(),
    "performance": PerformanceService(),
    "urge": UrgeService(),
    "arrival_proof": ArrivalProofService(),
}


def service_for(module: str) -> BaseModuleService | None:
    return SERVICES.get(module)
