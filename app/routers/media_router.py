"""内置配乐、在线免版权素材、主题风格与场景文案模板路由。"""
from __future__ import annotations

from pathlib import Path

from fastapi import APIRouter, HTTPException
from fastapi.responses import FileResponse

from .. import analyzer, bgm, presets, stock, store
from ..store import abs_path, load_project, probe_and_import
from ..themes import list_themes

router = APIRouter()


def _get_proj(pid: str):
    try:
        return load_project(pid)
    except ValueError:
        raise HTTPException(400, "无效的项目 ID")
    except FileNotFoundError:
        raise HTTPException(404, "项目不存在")


@router.get("/api/bgm")
def api_bgm_list(profile: bool = False):
    return {"tracks": bgm.list_tracks(with_profile=profile)}


@router.get("/api/bgm/resolve")
def api_bgm_resolve(track: str = "auto", scene: str = "", avg_shot_sec: float = 0.0):
    detail = bgm.resolve_track_detail(track, scene=scene, avg_shot_sec=avg_shot_sec)
    if not detail:
        raise HTTPException(404, "暂无内置 BGM")
    return {k: v for k, v in detail.items() if k != "path"}


@router.get("/api/bgm/{name}")
def api_bgm_file(name: str):
    p = bgm.BGM_DIR / Path(name).name
    if not p.exists():
        raise HTTPException(404)
    return FileResponse(p, media_type="audio/mpeg")


@router.get("/api/stock/search")
def api_stock_search(q: str, orientation: str = "landscape"):
    try:
        items = stock.search_stock(q, orientation=orientation, per_page=9)
        return {"items": items, "count": len(items)}
    except Exception as e:
        raise HTTPException(400, str(e))


@router.post("/api/projects/{pid}/stock/add")
def api_stock_add(pid: str, body: dict = None):
    """把在线素材加入项目（按搜索结果 URL 下载并分析）。"""
    from .. import main as _main

    _get_proj(pid)
    body = body or {}
    items = body.get("items") or ([body["item"]] if body.get("item") else [])
    if not items:
        raise HTTPException(400, "缺少素材信息")
    downloaded = []
    try:
        for it in items:
            tmp = None
            try:
                tmp = stock.download_to_project(pid, it)
                asset = probe_and_import(pid, tmp, f"在线_{it.get('query', '素材')}_{it.get('id', '')}.mp4")
                asset.tags = list(dict.fromkeys((asset.tags or []) + ["在线素材"]))
                if asset.kind == "video":
                    try:
                        asset.analysis = analyzer.analyze_video(abs_path(pid, asset.path))
                    except Exception:
                        pass
                downloaded.append(asset)
            except Exception as e:
                raise HTTPException(400, f"下载失败: {e}")
            finally:
                if tmp is not None:
                    try:
                        tmp.unlink(missing_ok=True)
                    except Exception:
                        pass
        with store.project_lock(pid):
            proj = _get_proj(pid)
            proj.assets.extend(downloaded)
            _main.save_project(proj)
    except Exception:
        for a in downloaded:
            store.cleanup_asset_files(pid, a)
        raise
    return {"assets": [a.model_dump() for a in downloaded]}


@router.get("/api/themes")
def api_themes():
    return {"themes": list_themes()}


@router.get("/api/presets")
def api_presets():
    return {"presets": presets.list_presets()}


@router.get("/api/templates")
def api_templates(scene: str = ""):
    return {"templates": presets.list_templates(scene)}
