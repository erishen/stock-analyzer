"""选股路由: 信号扫描 / 自定义条件选股 / 资产快照。"""

import logging
from contextlib import suppress

from fastapi import APIRouter, Request
from fastapi.responses import JSONResponse

from .. import api as _api
from ..api_cache import run_cached
from ..schemas import ScanRequest, ScanResponse, ScreenerCondition, ScreenerRequest, ScreenerResponse, SignalItem

logger = logging.getLogger(__name__)

router = APIRouter()


@router.post("/api/scan")
async def scan_signals(request: ScanRequest, http_request: Request):
    """扫描信号

    只缓存「一次全量扫描结果」, signal_type / min_score / limit 在内存中对
    全量结果做过滤与截断, 因此任何筛选组合都无需重跑昂贵的全市场扫描。
    """
    _api._demo_protect(http_request, "scan", request.refresh)
    if not _api.db_path.exists():
        return JSONResponse(content=ScanResponse(success=False, error="数据库不存在").to_dict())

    from scanner import SignalType

    def _fetch_full():
        from scanner import run_scan

        result = run_scan(
            db_path=_api.db_path,
            signal_type=None,
            min_score=0,
            parallel=True,
            max_workers=8,
        )
        return {
            "total_stocks": result.total_stocks,
            "summary": result.summary,
            "signals": [s.to_dict() for s in result.signals],  # 全量, 未过滤
            "diagnostics": result.diagnostics or {},
        }

    try:
        # 固定参数: 全量结果只受数据日期影响, 与过滤参数无关
        data = run_cached("scan", {"all": 1}, _fetch_full, force_refresh=request.refresh)
    except Exception as e:
        return JSONResponse(content=ScanResponse(success=False, error=_api._safe_error(e)).to_dict())

    # 内存中对全量结果做筛选 + 排序 + 取前 N, 秒回
    # 漏斗: 全市场 → 有数据可分析 → 每级过滤后剩余信号数 → 实际返回。
    # 这些计数以前是"静默"的: 数据缺失/异常/过滤过多都表现为"结果变少"。
    diag = data.get("diagnostics") or {}
    funnel = {
        "codes": int(diag.get("codes", data["total_stocks"])),
        "scanned": int(diag.get("scanned", data["total_stocks"])),
        "no_data": int(diag.get("no_data", 0)),
        "error": int(diag.get("error", 0)),
        "stocks_with_signals": int(diag.get("with_signals", 0)),
        "signals": len(data["signals"]),
    }

    if request.signal_type:
        st = None
        with suppress(ValueError):
            st = SignalType(request.signal_type)
        if st is not None:
            want = st.value
            filtered = [s for s in data["signals"] if s["signal_type"] == want]
            data = {**data, "signals": filtered}
            funnel["after_signal_type"] = len(filtered)

    if request.min_score > 0:
        data = {**data, "signals": [s for s in data["signals"] if s["score"] >= request.min_score]}
        funnel["after_min_score"] = len(data["signals"])

    top = sorted(data["signals"], key=lambda s: s["score"], reverse=True)[: request.limit]
    funnel["returned"] = len(top)
    signals = [
        SignalItem(
            code=s["code"],
            name=s.get("name") or s["code"],
            signal_type=s["signal_type"],
            strength=s["strength"],
            score=s["score"],
            price=s["price"],
            change_percent=s.get("change_percent", 0),
            date=s.get("date", ""),
        )
        for s in top
    ]
    return JSONResponse(
        content=ScanResponse(
            success=True,
            total_stocks=data["total_stocks"],
            signals_found=len(data["signals"]),
            signals=signals,
            summary=data["summary"],
            funnel=funnel,
        ).to_dict()
    )


@router.get("/api/screener/fields")
async def screener_fields():
    """返回自定义规则可选的字段列表(字段名 + 中文注释 + 分组)"""
    from scanner.screener import list_fields

    if not _api.db_path.exists():
        return JSONResponse(content={"success": False, "items": [], "error": "数据库不存在"})
    try:
        fields = list_fields(_api.db_path)
    except Exception as e:
        return JSONResponse(content={"success": False, "items": [], "error": str(e)})
    return JSONResponse(content={"success": True, "items": fields})


@router.get("/api/asset/snapshot")
async def asset_snapshot():
    """获取资产快照(市值/股本/估值)。无快照时返回 updated_at 为空。"""
    from data.asset import load_snapshot

    snap = load_snapshot()
    return JSONResponse(content={"success": True, **snap})


@router.post("/api/asset/refresh")
async def asset_refresh(http_request: Request):
    """拉取并更新全市场资产快照(东财源, 可能耗时数秒~数十秒)

    与 /api/update 同属「外部行情抓取」能力, 受 WEB_ENABLE_UPDATE 开关控制。
    抓取逻辑位于 data_tools/asset_fetch.py (不随仓库分发)。
    """
    _api._demo_protect(http_request, "asset_refresh")
    if not _api._update_enabled():
        return JSONResponse(
            content={"success": False, "message": "数据更新功能未开启 (WEB_ENABLE_UPDATE)"},
            status_code=403,
        )
    module = _api._import_asset_fetch()
    if module is None:
        return JSONResponse(
            content={"success": False, "message": "资产抓取模块未就绪 (data_tools/asset_fetch.py)"},
            status_code=500,
        )
    result = module.refresh_snapshot()
    code = 200 if result.get("success") else 500
    return JSONResponse(content={"success": result.get("success"), **result}, status_code=code)


@router.post("/api/screener")
async def screener_scan(request: ScreenerRequest):
    """自定义规则选股: 全部条件 AND 匹配, 结果取每只股票最近一天数据"""
    if not _api.db_path.exists():
        return JSONResponse(content=ScreenerResponse(success=False, error="数据库不存在").to_dict())

    from scanner.screener import scan as screener_scan

    try:
        conds = [
            ScreenerCondition(
                field=str(d.get("field") or "").strip(),
                op=str(d.get("op") or ">").strip(),
                value=float(d.get("value", 0) or 0),
            )
            for d in (request.conditions or [])
            if d.get("field")
        ]
        result = screener_scan(
            _api.db_path,
            conditions=conds,
            limit=request.limit if request.limit > 0 else 50,
            offset=max(0, request.offset),
            sort_field=request.sort_field,
            sort_dir=request.sort_dir,
        )
    except ValueError as e:
        return JSONResponse(content=ScreenerResponse(success=False, error=_api._safe_error(e)).to_dict())
    except Exception as e:  # pragma: no cover
        return JSONResponse(content=ScreenerResponse(success=False, error=_api._safe_error(e)).to_dict())

    return JSONResponse(
        content=ScreenerResponse(
            success=True,
            total=result["total"],
            date=result["date"],
            items=result["items"],
        ).to_dict()
    )
