"""商品中心：类目/品牌管理、多规格SPU-SKU、组合装BOM展开、平台商品映射、上下架矩阵、CSV导入导出"""
import csv, io, itertools, json, time
from flask import Blueprint, request, jsonify, Response
from ..db import q, x, now, log_event, get_setting, set_setting

MODULE = {"key": "products", "label": "商品中心", "icon": "🏷️", "order": 12}

SCHEMA = """
CREATE TABLE IF NOT EXISTS products_categories(
  id INTEGER PRIMARY KEY, parent_id INTEGER DEFAULT 0, name TEXT, level INTEGER DEFAULT 1,
  sort INTEGER DEFAULT 10, created_at REAL);
CREATE INDEX IF NOT EXISTS idx_products_cat_parent ON products_categories(parent_id);
CREATE TABLE IF NOT EXISTS products_brands(
  id INTEGER PRIMARY KEY, name TEXT UNIQUE, note TEXT DEFAULT '', created_at REAL);
CREATE TABLE IF NOT EXISTS products_spu(
  id INTEGER PRIMARY KEY, code TEXT UNIQUE, name TEXT, category_id INTEGER, brand_id INTEGER,
  cost REAL DEFAULT 0, price REAL DEFAULT 0, dims_json TEXT DEFAULT '[]', created_at REAL);
CREATE TABLE IF NOT EXISTS products_sku(
  id INTEGER PRIMARY KEY, spu_id INTEGER, product_id INTEGER UNIQUE, sku TEXT UNIQUE,
  specs_json TEXT DEFAULT '{}', created_at REAL);
CREATE INDEX IF NOT EXISTS idx_products_sku_spu ON products_sku(spu_id);
CREATE TABLE IF NOT EXISTS products_bom(
  id INTEGER PRIMARY KEY, product_id INTEGER UNIQUE, sku TEXT UNIQUE, name TEXT,
  price REAL DEFAULT 0, created_at REAL);
CREATE TABLE IF NOT EXISTS products_bom_items(
  id INTEGER PRIMARY KEY, bom_id INTEGER, component_product_id INTEGER, qty INTEGER DEFAULT 1,
  UNIQUE(bom_id, component_product_id));
CREATE TABLE IF NOT EXISTS products_bom_expand(
  id INTEGER PRIMARY KEY, ts REAL, order_id INTEGER, order_item_id INTEGER,
  combo_product_id INTEGER, component_product_id INTEGER, qty INTEGER,
  UNIQUE(order_item_id, component_product_id));
CREATE TABLE IF NOT EXISTS products_mappings(
  id INTEGER PRIMARY KEY, product_id INTEGER, shop_id INTEGER,
  platform_item_id TEXT, platform_sku_id TEXT DEFAULT '', created_at REAL,
  UNIQUE(product_id, shop_id));
CREATE INDEX IF NOT EXISTS idx_products_map_shop ON products_mappings(shop_id);
CREATE TABLE IF NOT EXISTS products_listing(
  id INTEGER PRIMARY KEY, product_id INTEGER, shop_id INTEGER,
  status TEXT DEFAULT 'OFF', updated_at REAL, UNIQUE(product_id, shop_id));
CREATE TABLE IF NOT EXISTS products_listing_logs(
  id INTEGER PRIMARY KEY, ts REAL, product_id INTEGER, shop_id INTEGER, action TEXT, operator TEXT);
CREATE TABLE IF NOT EXISTS products_dim_templates(
  id INTEGER PRIMARY KEY, name TEXT UNIQUE, dims_json TEXT DEFAULT '[]', created_at REAL);
"""

bp = Blueprint("m_products", __name__, url_prefix="/api/products")

MAX_LEVEL = 3            # 类目最多三级
MAX_COMBO_SKUS = 200     # 单次规格组合生成 SKU 上限
COMBO_ALERT_MIN = 5      # 组合装可售低于该值触发预警


def _fmt(ts):
    return time.strftime("%m-%d %H:%M", time.localtime(ts)) if ts else "-"


# ---------------------------------------------------------------- 类目 & 品牌

def _cat_children(pid):
    return q("SELECT * FROM products_categories WHERE parent_id=? ORDER BY sort,id", (pid,))


def _cat_tree(pid=0):
    out = []
    for c in _cat_children(pid):
        spu_n = q("SELECT COUNT(*) n FROM products_spu WHERE category_id=?", (c["id"],), one=True)["n"]
        out.append({"id": c["id"], "name": c["name"], "level": c["level"], "spu_n": spu_n,
                    "children": _cat_tree(c["id"])})
    return out


def _cat_descendants(cid):
    """返回类目自身 + 所有后代的 id 与名称集合，用于按类目筛选商品。"""
    ids, names, stack = [], [], [cid]
    while stack:
        cur = stack.pop()
        row = q("SELECT id,name FROM products_categories WHERE id=?", (cur,), one=True)
        if not row:
            continue
        ids.append(row["id"]); names.append(row["name"])
        stack.extend(c["id"] for c in _cat_children(row["id"]))
    return ids, names


def _cat_path(cid):
    parts, guard = [], 0
    while cid and guard < 5:
        row = q("SELECT id,name,parent_id FROM products_categories WHERE id=?", (cid,), one=True)
        if not row:
            break
        parts.insert(0, row["name"]); cid = row["parent_id"]; guard += 1
    return " / ".join(parts)


@bp.get("/categories")
def categories():
    flat = [dict(r, path=_cat_path(r["id"])) for r in
            q("SELECT * FROM products_categories ORDER BY level,sort,id")]
    return jsonify(tree=_cat_tree(0), flat=flat)


@bp.post("/categories")
def category_add():
    d = request.get_json(force=True)
    name, pid = (d.get("name") or "").strip(), int(d.get("parent_id") or 0)
    if not name:
        return jsonify(ok=False, msg="类目名称必填")
    level = 1
    if pid:
        parent = q("SELECT * FROM products_categories WHERE id=?", (pid,), one=True)
        if not parent:
            return jsonify(ok=False, msg="父类目不存在")
        if parent["level"] >= MAX_LEVEL:
            return jsonify(ok=False, msg=f"最多支持 {MAX_LEVEL} 级类目")
        level = parent["level"] + 1
    if q("SELECT 1 FROM products_categories WHERE parent_id=? AND name=?", (pid, name), one=True):
        return jsonify(ok=False, msg="同级下已存在同名类目")
    cid = x("INSERT INTO products_categories(parent_id,name,level,created_at) VALUES(?,?,?,?)",
            (pid, name, level, now()))
    log_event("products", f"新建类目「{name}」（{level} 级）")
    return jsonify(ok=True, id=cid, level=level)


@bp.post("/categories/<int:cid>/update")
def category_update(cid):
    d = request.get_json(force=True)
    name = (d.get("name") or "").strip()
    if not name:
        return jsonify(ok=False, msg="类目名称必填")
    row = q("SELECT * FROM products_categories WHERE id=?", (cid,), one=True)
    if not row:
        return jsonify(ok=False, msg="类目不存在")
    x("UPDATE products_categories SET name=? WHERE id=?", (name, cid))
    log_event("products", f"类目改名「{row['name']}」→「{name}」")
    return jsonify(ok=True)


@bp.post("/categories/<int:cid>/delete")
def category_delete(cid):
    row = q("SELECT * FROM products_categories WHERE id=?", (cid,), one=True)
    if not row:
        return jsonify(ok=False, msg="类目不存在")
    if q("SELECT 1 FROM products_categories WHERE parent_id=? LIMIT 1", (cid,), one=True):
        return jsonify(ok=False, msg="存在子类目，不能删除")
    if q("SELECT 1 FROM products_spu WHERE category_id=? LIMIT 1", (cid,), one=True):
        return jsonify(ok=False, msg="类目下挂有 SPU，不能删除")
    x("DELETE FROM products_categories WHERE id=?", (cid,))
    log_event("products", f"删除类目「{row['name']}」")
    return jsonify(ok=True)


@bp.post("/categories/<int:cid>/sort")
def category_sort(cid):
    """同级排序调整：up/down 与相邻兄弟类目交换展示顺序。"""
    direction = (request.get_json(force=True).get("direction") or "").strip()
    if direction not in ("up", "down"):
        return jsonify(ok=False, msg="direction 必须为 up/down")
    row = q("SELECT * FROM products_categories WHERE id=?", (cid,), one=True)
    if not row:
        return jsonify(ok=False, msg="类目不存在")
    siblings = _cat_children(row["parent_id"])
    idx = next(i for i, s in enumerate(siblings) if s["id"] == cid)
    swap = idx - 1 if direction == "up" else idx + 1
    if swap < 0 or swap >= len(siblings):
        return jsonify(ok=False, msg="已经在边界位置")
    other = siblings[swap]
    # sort 值相同时先按位置重排出唯一序号，再交换
    if row["sort"] == other["sort"]:
        for i, s in enumerate(siblings, 1):
            x("UPDATE products_categories SET sort=? WHERE id=?", (i * 10, s["id"]))
        row = q("SELECT * FROM products_categories WHERE id=?", (cid,), one=True)
        other = q("SELECT * FROM products_categories WHERE id=?", (other["id"],), one=True)
    x("UPDATE products_categories SET sort=? WHERE id=?", (other["sort"], cid))
    x("UPDATE products_categories SET sort=? WHERE id=?", (row["sort"], other["id"]))
    return jsonify(ok=True)


def _subtree_depth(cid):
    """类目子树深度（含自身）。"""
    kids = _cat_children(cid)
    return 1 + (max(_subtree_depth(c["id"]) for c in kids) if kids else 0)


def _is_descendant(candidate, root):
    """candidate 是否位于 root 的子树内（含 root 自身）。"""
    if candidate == root:
        return True
    row = q("SELECT parent_id FROM products_categories WHERE id=?", (candidate,), one=True)
    while row and row["parent_id"]:
        if row["parent_id"] == root:
            return True
        row = q("SELECT parent_id FROM products_categories WHERE id=?", (row["parent_id"],), one=True)
    return False


def _relevel(cid, level):
    x("UPDATE products_categories SET level=? WHERE id=?", (level, cid))
    for c in _cat_children(cid):
        _relevel(c["id"], level + 1)


@bp.post("/categories/<int:cid>/move")
def category_move(cid):
    """类目挂载调整：移动到新父类目（含子树），校验环与三级深度限制。"""
    d = request.get_json(force=True)
    new_pid = int(d.get("parent_id") or 0)
    row = q("SELECT * FROM products_categories WHERE id=?", (cid,), one=True)
    if not row:
        return jsonify(ok=False, msg="类目不存在")
    if new_pid == row["parent_id"]:
        return jsonify(ok=False, msg="目标父类目未变化")
    new_level = 1
    if new_pid:
        parent = q("SELECT * FROM products_categories WHERE id=?", (new_pid,), one=True)
        if not parent:
            return jsonify(ok=False, msg="目标父类目不存在")
        if _is_descendant(new_pid, cid):
            return jsonify(ok=False, msg="不能移动到自身或子类目下")
        new_level = parent["level"] + 1
    if new_level + _subtree_depth(cid) - 1 > MAX_LEVEL:
        return jsonify(ok=False, msg=f"移动后子树将超过 {MAX_LEVEL} 级限制")
    if q("SELECT 1 FROM products_categories WHERE parent_id=? AND name=? AND id<>?",
         (new_pid, row["name"], cid), one=True):
        return jsonify(ok=False, msg="目标层级下已存在同名类目")
    x("UPDATE products_categories SET parent_id=? WHERE id=?", (new_pid, cid))
    _relevel(cid, new_level)
    log_event("products", f"类目「{row['name']}」移动到 {'根层级' if not new_pid else '#' + str(new_pid)}")
    return jsonify(ok=True, level=new_level)


@bp.get("/dim-templates")
def dim_templates():
    rows = q("SELECT * FROM products_dim_templates ORDER BY id")
    for r in rows:
        r["dims"] = json.loads(r.pop("dims_json") or "[]")
    return jsonify(rows=rows)


@bp.post("/dim-templates")
def dim_template_add():
    """常用规格维度模板：新建 SPU 时一键套用。"""
    d = request.get_json(force=True)
    name, dims = (d.get("name") or "").strip(), d.get("dims") or []
    if not name:
        return jsonify(ok=False, msg="模板名称必填")
    if q("SELECT 1 FROM products_dim_templates WHERE name=?", (name,), one=True):
        return jsonify(ok=False, msg="模板名已存在")
    for dim in dims:
        if not (dim.get("name") or "").strip() or not [v for v in (dim.get("values") or []) if str(v).strip()]:
            return jsonify(ok=False, msg="模板维度需要名称与至少一个规格值")
    tid = x("INSERT INTO products_dim_templates(name,dims_json,created_at) VALUES(?,?,?)",
            (name, json.dumps(dims, ensure_ascii=False), now()))
    log_event("products", f"新建规格模板「{name}」（{len(dims)} 个维度）")
    return jsonify(ok=True, id=tid)


@bp.post("/dim-templates/<int:tid>/delete")
def dim_template_delete(tid):
    x("DELETE FROM products_dim_templates WHERE id=?", (tid,))
    return jsonify(ok=True)


@bp.get("/brands")
def brands():
    rows = q("""SELECT b.*, (SELECT COUNT(*) FROM products_spu s WHERE s.brand_id=b.id) spu_n
                FROM products_brands b ORDER BY b.id""")
    return jsonify(rows=rows)


@bp.post("/brands")
def brand_add():
    d = request.get_json(force=True)
    name = (d.get("name") or "").strip()
    if not name:
        return jsonify(ok=False, msg="品牌名称必填")
    if q("SELECT 1 FROM products_brands WHERE name=?", (name,), one=True):
        return jsonify(ok=False, msg="品牌已存在")
    bid = x("INSERT INTO products_brands(name,note,created_at) VALUES(?,?,?)",
            (name, (d.get("note") or "").strip(), now()))
    log_event("products", f"新建品牌「{name}」")
    return jsonify(ok=True, id=bid)


@bp.post("/brands/<int:bid>/update")
def brand_update(bid):
    d = request.get_json(force=True)
    name = (d.get("name") or "").strip()
    row = q("SELECT * FROM products_brands WHERE id=?", (bid,), one=True)
    if not row:
        return jsonify(ok=False, msg="品牌不存在")
    if not name:
        return jsonify(ok=False, msg="品牌名称必填")
    dup = q("SELECT id FROM products_brands WHERE name=?", (name,), one=True)
    if dup and dup["id"] != bid:
        return jsonify(ok=False, msg="品牌名已被占用")
    x("UPDATE products_brands SET name=?, note=? WHERE id=?",
      (name, (d.get("note") if d.get("note") is not None else row["note"]), bid))
    log_event("products", f"品牌更新「{row['name']}」→「{name}」")
    return jsonify(ok=True)


@bp.post("/brands/<int:bid>/delete")
def brand_delete(bid):
    if q("SELECT 1 FROM products_spu WHERE brand_id=? LIMIT 1", (bid,), one=True):
        return jsonify(ok=False, msg="品牌下挂有 SPU，不能删除")
    x("DELETE FROM products_brands WHERE id=?", (bid,))
    return jsonify(ok=True)


# ---------------------------------------------------------------- SPU / SKU

def _create_core_product(sku, name, category, cost, price, safety=20):
    """向核心 products 表插入新 SKU，并为所有仓库初始化 stocks=0（模块规范允许的业务动作）。"""
    pid = x("INSERT INTO products(sku,name,category,cost,price,safety_stock) VALUES(?,?,?,?,?,?)",
            (sku, name, category, round(float(cost or 0), 2), round(float(price or 0), 2), safety))
    for w in q("SELECT id FROM warehouses"):
        x("INSERT OR IGNORE INTO stocks(product_id,warehouse_id,qty,locked) VALUES(?,?,0,0)",
          (pid, w["id"]))
    return pid


def _gen_skus_for_spu(spu_id, code, name, category_name, cost, price, dims):
    """按规格维度做笛卡尔积生成 SKU；无维度则生成单 SKU。返回生成的 sku 列表。"""
    dim_names = [d["name"] for d in dims]
    value_lists = [d["values"] for d in dims]
    combos = list(itertools.product(*value_lists)) if value_lists else [()]
    created = []
    for i, combo in enumerate(combos, 1):
        sku_code = f"{code}-{i:02d}" if value_lists else code
        specs = dict(zip(dim_names, combo))
        sku_name = f"{name} {'/'.join(combo)}" if combo else name
        pid = _create_core_product(sku_code, sku_name, category_name, cost, price)
        x("INSERT INTO products_sku(spu_id,product_id,sku,specs_json,created_at) VALUES(?,?,?,?,?)",
          (spu_id, pid, sku_code, json.dumps(specs, ensure_ascii=False), now()))
        created.append(sku_code)
    return created


@bp.post("/spu")
def spu_create():
    d = request.get_json(force=True)
    name, code = (d.get("name") or "").strip(), (d.get("code") or "").strip().upper()
    if not name or not code:
        return jsonify(ok=False, msg="SPU 名称与编码必填")
    if q("SELECT 1 FROM products_spu WHERE code=?", (code,), one=True):
        return jsonify(ok=False, msg=f"SPU 编码 {code} 已存在")
    dims = d.get("dims") or []
    for dim in dims:
        dim["name"] = (dim.get("name") or "").strip()
        dim["values"] = [str(v).strip() for v in (dim.get("values") or []) if str(v).strip()]
        if not dim["name"] or not dim["values"]:
            return jsonify(ok=False, msg="规格维度需要名称与至少一个规格值")
        if len(set(dim["values"])) != len(dim["values"]):
            return jsonify(ok=False, msg=f"维度「{dim['name']}」存在重复规格值")
    n_combo = 1
    for dim in dims:
        n_combo *= len(dim["values"])
    if n_combo > MAX_COMBO_SKUS:
        return jsonify(ok=False, msg=f"组合数 {n_combo} 超过上限 {MAX_COMBO_SKUS}")
    cat_id, brand_id = int(d.get("category_id") or 0), int(d.get("brand_id") or 0)
    cat = q("SELECT name FROM products_categories WHERE id=?", (cat_id,), one=True)
    cat_name = cat["name"] if cat else "未分类"
    # 预检生成的 SKU 编码是否与核心表冲突
    probe = [f"{code}-{i:02d}" for i in range(1, n_combo + 1)] if dims else [code]
    for s in probe:
        if q("SELECT 1 FROM products WHERE sku=?", (s,), one=True):
            return jsonify(ok=False, msg=f"SKU 编码 {s} 已被占用")
    spu_id = x("""INSERT INTO products_spu(code,name,category_id,brand_id,cost,price,dims_json,created_at)
                  VALUES(?,?,?,?,?,?,?,?)""",
               (code, name, cat_id, brand_id, round(float(d.get("cost") or 0), 2),
                round(float(d.get("price") or 0), 2), json.dumps(dims, ensure_ascii=False), now()))
    skus = _gen_skus_for_spu(spu_id, code, name, cat_name, d.get("cost"), d.get("price"), dims)
    log_event("products", f"新建 SPU「{name}」({code})，规格组合生成 {len(skus)} 个 SKU")
    return jsonify(ok=True, spu_id=spu_id, skus=skus)


@bp.get("/spu/<int:sid>")
def spu_detail(sid):
    spu = q("SELECT * FROM products_spu WHERE id=?", (sid,), one=True)
    if not spu:
        return jsonify(ok=False, msg="SPU 不存在")
    spu["dims"] = json.loads(spu.pop("dims_json") or "[]")
    spu["category"] = _cat_path(spu["category_id"]) or "未分类"
    spu["created"] = _fmt(spu.pop("created_at"))
    skus = q("""SELECT k.sku, k.specs_json, p.id product_id, p.name, p.cost, p.price,
                (SELECT COALESCE(SUM(qty-locked),0) FROM stocks s WHERE s.product_id=p.id) available
                FROM products_sku k JOIN products p ON p.id=k.product_id
                WHERE k.spu_id=? ORDER BY k.id""", (sid,))
    for s in skus:
        s["specs"] = json.loads(s.pop("specs_json") or "{}")
    return jsonify(ok=True, spu=spu, skus=skus)


@bp.post("/spu/<int:sid>/add-value")
def spu_add_value(sid):
    """给已有 SPU 的某个规格维度补充新规格值，增量生成缺失的 SKU 组合。"""
    d = request.get_json(force=True)
    dim_name, value = (d.get("dim") or "").strip(), (d.get("value") or "").strip()
    if not dim_name or not value:
        return jsonify(ok=False, msg="维度名与新规格值必填")
    spu = q("SELECT * FROM products_spu WHERE id=?", (sid,), one=True)
    if not spu:
        return jsonify(ok=False, msg="SPU 不存在")
    dims = json.loads(spu["dims_json"] or "[]")
    dim = next((x0 for x0 in dims if x0["name"] == dim_name), None)
    if not dim:
        return jsonify(ok=False, msg=f"SPU 不存在维度「{dim_name}」")
    if value in dim["values"]:
        return jsonify(ok=False, msg=f"规格值「{value}」已存在")
    # 新增组合 = 新值 × 其余维度的全部既有值（保持维度顺序）
    pools = [[value] if x0["name"] == dim_name else x0["values"] for x0 in dims]
    new_combos = list(itertools.product(*pools))
    seq = q("SELECT COUNT(*) n FROM products_sku WHERE spu_id=?", (sid,), one=True)["n"]
    cat = q("SELECT name FROM products_categories WHERE id=?", (spu["category_id"],), one=True)
    cat_name = cat["name"] if cat else "未分类"
    created = []
    for i, combo in enumerate(new_combos, 1):
        sku_code = f"{spu['code']}-{seq + i:02d}"
        if q("SELECT 1 FROM products WHERE sku=?", (sku_code,), one=True):
            return jsonify(ok=False, msg=f"SKU 编码 {sku_code} 已被占用")
        specs = {x0["name"]: v for x0, v in zip(dims, combo)}
        pid = _create_core_product(sku_code, f"{spu['name']} {'/'.join(combo)}",
                                   cat_name, spu["cost"], spu["price"])
        x("INSERT INTO products_sku(spu_id,product_id,sku,specs_json,created_at) VALUES(?,?,?,?,?)",
          (sid, pid, sku_code, json.dumps(specs, ensure_ascii=False), now()))
        created.append(sku_code)
    dim["values"].append(value)
    x("UPDATE products_spu SET dims_json=? WHERE id=?",
      (json.dumps(dims, ensure_ascii=False), sid))
    log_event("products", f"SPU {spu['code']} 维度「{dim_name}」+「{value}」：增量生成 {len(created)} 个 SKU")
    return jsonify(ok=True, skus=created)


@bp.get("/spu/list")
def spu_list():
    rows = q("""SELECT s.*, b.name brand,
                (SELECT COUNT(*) FROM products_sku k WHERE k.spu_id=s.id) sku_n
                FROM products_spu s LEFT JOIN products_brands b ON b.id=s.brand_id
                ORDER BY s.id DESC""")
    for r in rows:
        r["category"] = _cat_path(r["category_id"]) or "未分类"
        r["dims"] = json.loads(r.pop("dims_json") or "[]")
        r["created"] = _fmt(r.pop("created_at"))
    return jsonify(rows=rows)


@bp.get("/sku/list")
def sku_list():
    kw = (request.args.get("kw") or "").strip()
    cat_id = int(request.args.get("category_id") or 0)
    page, size = max(1, int(request.args.get("page") or 1)), 15
    where, args = ["1=1"], []
    if kw:
        where.append("(p.sku LIKE ? OR p.name LIKE ?)")
        args += [f"%{kw}%", f"%{kw}%"]
    if cat_id:
        ids, names = _cat_descendants(cat_id)
        ph_i = ",".join("?" * len(ids)) or "0"
        ph_n = ",".join("?" * len(names)) or "''"
        where.append(f"(sp.category_id IN ({ph_i}) OR p.category IN ({ph_n}))")
        args += ids + names
    cond = " AND ".join(where)
    base = f"""FROM products p
               LEFT JOIN products_sku ms ON ms.product_id=p.id
               LEFT JOIN products_spu sp ON sp.id=ms.spu_id
               LEFT JOIN products_brands b ON b.id=sp.brand_id
               WHERE {cond}"""
    total = q(f"SELECT COUNT(*) n {base}", args, one=True)["n"]
    rows = q(f"""SELECT p.id,p.sku,p.name,p.category,p.cost,p.price,p.safety_stock,
                 ms.specs_json, sp.code spu_code, sp.name spu_name, b.name brand,
                 (SELECT COALESCE(SUM(qty-locked),0) FROM stocks st WHERE st.product_id=p.id) available,
                 (SELECT COUNT(*) FROM products_mappings m WHERE m.product_id=p.id) mapped_n,
                 (SELECT COUNT(*) FROM products_listing l WHERE l.product_id=p.id AND l.status='ON') on_n,
                 (SELECT 1 FROM products_bom bo WHERE bo.product_id=p.id) is_combo
                 {base} ORDER BY p.id DESC LIMIT ? OFFSET ?""",
             args + [size, (page - 1) * size])
    shop_n = q("SELECT COUNT(*) n FROM shops WHERE enabled=1", one=True)["n"]
    for r in rows:
        r["specs"] = json.loads(r.pop("specs_json") or "{}")
        r["is_combo"] = bool(r["is_combo"])
    return jsonify(rows=rows, total=total, size=size, shop_n=shop_n)


@bp.post("/sku/<int:pid>/update")
def sku_update(pid):
    """商品资料维护：售价/成本/安全库存/名称（明确业务动作，写核心 products 并留痕）。"""
    p = q("SELECT * FROM products WHERE id=?", (pid,), one=True)
    if not p:
        return jsonify(ok=False, msg="商品不存在")
    d = request.get_json(force=True)
    fields, args, changes = [], [], []
    if d.get("name") is not None and str(d["name"]).strip():
        fields.append("name=?"); args.append(str(d["name"]).strip())
        changes.append(f"名称→{str(d['name']).strip()}")
    for key, label in (("price", "售价"), ("cost", "成本")):
        if d.get(key) is not None:
            try:
                v = round(float(d[key]), 2)
            except (TypeError, ValueError):
                return jsonify(ok=False, msg=f"{label}必须是数字")
            if v < 0 or (key == "price" and v == 0):
                return jsonify(ok=False, msg=f"{label}不合法")
            fields.append(f"{key}=?"); args.append(v); changes.append(f"{label}→{v}")
    if d.get("safety_stock") is not None:
        try:
            v = int(d["safety_stock"])
        except (TypeError, ValueError):
            return jsonify(ok=False, msg="安全库存必须是整数")
        if v < 0:
            return jsonify(ok=False, msg="安全库存不能为负")
        fields.append("safety_stock=?"); args.append(v); changes.append(f"安全库存→{v}")
    if not fields:
        return jsonify(ok=False, msg="没有需要更新的字段")
    x(f"UPDATE products SET {','.join(fields)} WHERE id=?", (*args, pid))
    log_event("products", f"商品资料更新 {p['sku']}：{'，'.join(changes)}")
    return jsonify(ok=True)


# ---------------------------------------------------------------- 组合装 BOM

def _combo_available(bom_id):
    """组合装可售 = min(成分可售 // 用量)。"""
    items = q("""SELECT i.qty, i.component_product_id pid,
                 (SELECT COALESCE(SUM(qty-locked),0) FROM stocks s WHERE s.product_id=i.component_product_id) avail
                 FROM products_bom_items i WHERE i.bom_id=?""", (bom_id,))
    if not items:
        return 0
    return min(int(it["avail"] // max(1, it["qty"])) for it in items)


@bp.post("/bom")
def bom_create():
    d = request.get_json(force=True)
    name, sku = (d.get("name") or "").strip(), (d.get("sku") or "").strip().upper()
    comps = d.get("components") or []
    if not name or not sku:
        return jsonify(ok=False, msg="组合装名称与 SKU 编码必填")
    if not comps:
        return jsonify(ok=False, msg="至少需要一个成分 SKU")
    if q("SELECT 1 FROM products WHERE sku=?", (sku,), one=True):
        return jsonify(ok=False, msg=f"SKU 编码 {sku} 已被占用")
    resolved, cost_sum = [], 0.0
    for c in comps:
        csku, qty = (c.get("sku") or "").strip(), int(c.get("qty") or 0)
        if qty <= 0:
            return jsonify(ok=False, msg=f"成分 {csku} 用量必须为正整数")
        p = q("SELECT id,cost FROM products WHERE sku=?", (csku,), one=True)
        if not p:
            return jsonify(ok=False, msg=f"成分 SKU {csku} 不存在")
        if q("SELECT 1 FROM products_bom WHERE product_id=?", (p["id"],), one=True):
            return jsonify(ok=False, msg=f"成分 {csku} 本身是组合装，不支持嵌套")
        if any(r[0] == p["id"] for r in resolved):
            return jsonify(ok=False, msg=f"成分 {csku} 重复")
        resolved.append((p["id"], qty))
        cost_sum += (p["cost"] or 0) * qty
    price = round(float(d.get("price") or 0), 2)
    pid = _create_core_product(sku, name, "组合装", round(cost_sum, 2), price, safety=0)
    bom_id = x("INSERT INTO products_bom(product_id,sku,name,price,created_at) VALUES(?,?,?,?,?)",
               (pid, sku, name, price, now()))
    for cpid, qty in resolved:
        x("INSERT INTO products_bom_items(bom_id,component_product_id,qty) VALUES(?,?,?)",
          (bom_id, cpid, qty))
    log_event("products", f"新建组合装「{name}」({sku})：{len(resolved)} 个成分")
    return jsonify(ok=True, bom_id=bom_id, product_id=pid)


@bp.get("/bom/list")
def bom_list():
    rows = q("SELECT * FROM products_bom ORDER BY id DESC")
    for r in rows:
        r["items"] = q("""SELECT i.qty, p.sku, p.name,
                          (SELECT COALESCE(SUM(qty-locked),0) FROM stocks s WHERE s.product_id=p.id) avail
                          FROM products_bom_items i JOIN products p ON p.id=i.component_product_id
                          WHERE i.bom_id=?""", (r["id"],))
        r["available"] = _combo_available(r["id"])
        r["created"] = _fmt(r.pop("created_at"))
    return jsonify(rows=rows)


@bp.post("/bom/<int:bid>/update")
def bom_update(bid):
    """调整组合装配方：整体替换成分清单，可同步改名/改价；成本按新配方重算并回写核心商品。"""
    row = q("SELECT * FROM products_bom WHERE id=?", (bid,), one=True)
    if not row:
        return jsonify(ok=False, msg="组合装不存在")
    d = request.get_json(force=True)
    comps = d.get("components") or []
    if not comps:
        return jsonify(ok=False, msg="至少需要一个成分 SKU")
    resolved, cost_sum = [], 0.0
    for c in comps:
        csku, qty = (c.get("sku") or "").strip(), int(c.get("qty") or 0)
        if qty <= 0:
            return jsonify(ok=False, msg=f"成分 {csku} 用量必须为正整数")
        p = q("SELECT id,cost FROM products WHERE sku=?", (csku,), one=True)
        if not p:
            return jsonify(ok=False, msg=f"成分 SKU {csku} 不存在")
        if p["id"] == row["product_id"]:
            return jsonify(ok=False, msg="组合装不能包含自身")
        if q("SELECT 1 FROM products_bom WHERE product_id=?", (p["id"],), one=True):
            return jsonify(ok=False, msg=f"成分 {csku} 本身是组合装，不支持嵌套")
        if any(r0[0] == p["id"] for r0 in resolved):
            return jsonify(ok=False, msg=f"成分 {csku} 重复")
        resolved.append((p["id"], qty))
        cost_sum += (p["cost"] or 0) * qty
    name = (d.get("name") or "").strip() or row["name"]
    price = round(float(d.get("price") or row["price"]), 2)
    x("DELETE FROM products_bom_items WHERE bom_id=?", (bid,))
    for cpid, qty in resolved:
        x("INSERT INTO products_bom_items(bom_id,component_product_id,qty) VALUES(?,?,?)",
          (bid, cpid, qty))
    x("UPDATE products_bom SET name=?, price=? WHERE id=?", (name, price, bid))
    x("UPDATE products SET name=?, price=?, cost=? WHERE id=?",
      (name, price, round(cost_sum, 2), row["product_id"]))
    log_event("products", f"组合装「{name}」({row['sku']}) 配方调整：{len(resolved)} 个成分，成本重算 ¥{round(cost_sum, 2)}")
    return jsonify(ok=True, cost=round(cost_sum, 2), available=_combo_available(bid))


@bp.post("/bom/<int:bid>/delete")
def bom_delete(bid):
    row = q("SELECT * FROM products_bom WHERE id=?", (bid,), one=True)
    if not row:
        return jsonify(ok=False, msg="组合装不存在")
    if q("SELECT 1 FROM products_bom_expand WHERE combo_product_id=? LIMIT 1",
         (row["product_id"],), one=True):
        return jsonify(ok=False, msg="已有订单展开记录，不能删除")
    x("DELETE FROM products_bom_items WHERE bom_id=?", (bid,))
    x("DELETE FROM products_bom WHERE id=?", (bid,))
    log_event("products", f"删除组合装「{row['name']}」({row['sku']})")
    return jsonify(ok=True)


def _job_expand_bom():
    """定时任务：扫描订单项中的组合 SKU，展开为基础 SKU 明细（只写模块表，不改核心 order_items）。"""
    _ensure_demo_catalog()
    pend = q("""SELECT oi.id oiid, oi.order_id, oi.product_id, oi.qty
                FROM order_items oi JOIN products_bom b ON b.product_id=oi.product_id
                WHERE oi.id NOT IN (SELECT DISTINCT order_item_id FROM products_bom_expand)""")
    n = 0
    for r in pend:
        bom = q("SELECT id FROM products_bom WHERE product_id=?", (r["product_id"],), one=True)
        items = q("SELECT component_product_id,qty FROM products_bom_items WHERE bom_id=?", (bom["id"],))
        for it in items:
            x("""INSERT OR IGNORE INTO products_bom_expand
                 (ts,order_id,order_item_id,combo_product_id,component_product_id,qty)
                 VALUES(?,?,?,?,?,?)""",
              (now(), r["order_id"], r["oiid"], r["product_id"],
               it["component_product_id"], it["qty"] * r["qty"]))
        n += 1
    if n:
        log_event("products", f"组合装展开：处理 {n} 个订单项")
    return n


def _job_combo_alert():
    """定时任务：组合装可售低于阈值时向核心 alerts 插入预警（同一组合未处理时不重复报）。"""
    n = 0
    for b in q("SELECT * FROM products_bom"):
        avail = _combo_available(b["id"])
        title = f"组合装 {b['sku']} 可售不足"
        if avail >= COMBO_ALERT_MIN:
            continue
        if q("SELECT 1 FROM alerts WHERE atype='COMBO_STOCK' AND title=? AND status='OPEN'",
             (title,), one=True):
            continue
        x("INSERT INTO alerts(ts,level,atype,title,detail,status) VALUES(?,?,?,?,?,'OPEN')",
          (now(), "MED", "COMBO_STOCK", title,
           f"「{b['name']}」当前组合可售 {avail}（阈值 {COMBO_ALERT_MIN}），请补充成分库存"))
        n += 1
    if n:
        log_event("products", f"组合装库存预警：新增 {n} 条告警")
    return n


@bp.get("/bom/alerts")
def bom_alerts():
    rows = q("""SELECT id,ts,level,title,detail,status FROM alerts
                WHERE atype='COMBO_STOCK' ORDER BY id DESC LIMIT 20""")
    for r in rows:
        r["time"] = _fmt(r.pop("ts"))
    return jsonify(rows=rows, threshold=COMBO_ALERT_MIN)


@bp.get("/bom/expansions")
def bom_expansions():
    rows = q("""SELECT e.*, o.platform_no, cp.sku combo_sku, mp.sku comp_sku, mp.name comp_name
                FROM products_bom_expand e
                LEFT JOIN orders o ON o.id=e.order_id
                LEFT JOIN products cp ON cp.id=e.combo_product_id
                LEFT JOIN products mp ON mp.id=e.component_product_id
                ORDER BY e.id DESC LIMIT 50""")
    for r in rows:
        r["time"] = _fmt(r.pop("ts"))
    return jsonify(rows=rows)


@bp.post("/bom/expand-now")
def bom_expand_now():
    n = _job_expand_bom()
    _job_combo_alert()
    return jsonify(ok=True, expanded=n)


# ---------------------------------------------------------------- 平台商品映射

@bp.get("/mappings")
def mappings():
    shop_id = int(request.args.get("shop_id") or 0)
    where, args = "", ()
    if shop_id:
        where, args = "WHERE m.shop_id=?", (shop_id,)
    rows = q(f"""SELECT m.*, p.sku, p.name pname, s.name shop_name, s.platform
                 FROM products_mappings m
                 JOIN products p ON p.id=m.product_id JOIN shops s ON s.id=m.shop_id
                 {where} ORDER BY m.id DESC""", args)
    for r in rows:
        r["created"] = _fmt(r.pop("created_at"))
    return jsonify(rows=rows, shops=q("SELECT id,code,name,platform FROM shops WHERE enabled=1"))


@bp.get("/mappings/export.csv")
def mappings_export():
    rows = q("""SELECT p.sku, s.code shop_code, s.platform, m.platform_item_id, m.platform_sku_id
                FROM products_mappings m
                JOIN products p ON p.id=m.product_id JOIN shops s ON s.id=m.shop_id ORDER BY m.id""")
    buf = io.StringIO()
    w = csv.writer(buf)
    w.writerow(["sku", "shop_code", "platform", "platform_item_id", "platform_sku_id"])
    for r in rows:
        w.writerow([r["sku"], r["shop_code"], r["platform"], r["platform_item_id"], r["platform_sku_id"]])
    return Response(buf.getvalue(), mimetype="text/csv; charset=utf-8",
                    headers={"Content-Disposition": "attachment; filename=product_mappings.csv"})


@bp.post("/mappings/bind")
def mappings_bind():
    """批量绑定：逐行校验（SKU 存在、店铺存在、本地/平台侧均不允许重复映射），返回逐行结果。"""
    rows = request.get_json(force=True).get("rows") or []
    results, ok_n = [], 0
    for i, r in enumerate(rows, 1):
        sku = (r.get("sku") or "").strip()
        pf_item = (r.get("platform_item_id") or "").strip()
        pf_sku = (r.get("platform_sku_id") or "").strip()
        res = {"line": i, "sku": sku, "ok": False}
        p = q("SELECT id FROM products WHERE sku=?", (sku,), one=True)
        shop = None
        if r.get("shop_id"):
            shop = q("SELECT * FROM shops WHERE id=?", (int(r["shop_id"]),), one=True)
        elif r.get("shop_code"):
            shop = q("SELECT * FROM shops WHERE code=?", ((r["shop_code"] or "").strip(),), one=True)
        if not sku or not p:
            res["msg"] = f"SKU {sku or '(空)'} 不存在"
        elif not shop:
            res["msg"] = "店铺不存在"
        elif not pf_item:
            res["msg"] = "平台商品ID必填"
        elif q("SELECT 1 FROM products_mappings WHERE product_id=? AND shop_id=?",
               (p["id"], shop["id"]), one=True):
            res["msg"] = f"{sku} 在店铺 {shop['code']} 已有映射"
        elif q("""SELECT 1 FROM products_mappings WHERE shop_id=? AND platform_item_id=?
                  AND platform_sku_id=?""", (shop["id"], pf_item, pf_sku), one=True):
            res["msg"] = f"平台ID {pf_item}/{pf_sku or '-'} 已绑定其他 SKU"
        else:
            x("""INSERT INTO products_mappings(product_id,shop_id,platform_item_id,platform_sku_id,created_at)
                 VALUES(?,?,?,?,?)""", (p["id"], shop["id"], pf_item, pf_sku, now()))
            res.update(ok=True, msg="绑定成功")
            ok_n += 1
        results.append(res)
    if ok_n:
        log_event("products", f"平台映射批量绑定：成功 {ok_n}/{len(rows)} 条")
    return jsonify(ok=True, results=results, ok_n=ok_n, total=len(rows))


@bp.post("/mappings/<int:mid>/delete")
def mapping_delete(mid):
    row = q("""SELECT m.id, p.sku, s.code FROM products_mappings m
               JOIN products p ON p.id=m.product_id JOIN shops s ON s.id=m.shop_id
               WHERE m.id=?""", (mid,), one=True)
    if not row:
        return jsonify(ok=False, msg="映射不存在")
    x("DELETE FROM products_mappings WHERE id=?", (mid,))
    log_event("products", f"解绑映射：{row['sku']} × {row['code']}")
    return jsonify(ok=True)


@bp.get("/mappings/unmapped")
def unmapped():
    """未映射预警：启用店铺中缺失映射的 SKU 清单。"""
    shops = q("SELECT id,code,name FROM shops WHERE enabled=1 ORDER BY id")
    rows = []
    for p in q("SELECT id,sku,name FROM products ORDER BY id"):
        missing = [s["code"] for s in shops if not q(
            "SELECT 1 FROM products_mappings WHERE product_id=? AND shop_id=?",
            (p["id"], s["id"]), one=True)]
        if missing:
            rows.append({"sku": p["sku"], "name": p["name"], "missing": missing})
    return jsonify(rows=rows, shop_n=len(shops))


# ---------------------------------------------------------------- 上下架管理

@bp.get("/listing/matrix")
def listing_matrix():
    shops = q("SELECT id,code,name,platform FROM shops WHERE enabled=1 ORDER BY id")
    prods = q("""SELECT p.id,p.sku,p.name,
                 (SELECT COALESCE(SUM(qty-locked),0) FROM stocks s WHERE s.product_id=p.id) available
                 FROM products p ORDER BY p.id LIMIT 60""")
    lmap = {(l["product_id"], l["shop_id"]): l["status"]
            for l in q("SELECT product_id,shop_id,status FROM products_listing")}
    for p in prods:
        p["cells"] = []
        for s in shops:
            st = lmap.get((p["id"], s["id"]), "OFF")
            # 下架店铺不再分配库存：可分配展示为 0
            p["cells"].append({"shop_id": s["id"], "status": st,
                               "allocatable": p["available"] if st == "ON" else 0})
    logs = q("""SELECT g.ts, g.action, g.operator, p.sku, s.code shop
                FROM products_listing_logs g
                LEFT JOIN products p ON p.id=g.product_id LEFT JOIN shops s ON s.id=g.shop_id
                ORDER BY g.id DESC LIMIT 30""")
    for g in logs:
        g["time"] = _fmt(g.pop("ts"))
    return jsonify(shops=shops, rows=prods, logs=logs)


def _set_listing(pid, sid, action, operator):
    x("""INSERT INTO products_listing(product_id,shop_id,status,updated_at) VALUES(?,?,?,?)
         ON CONFLICT(product_id,shop_id) DO UPDATE SET status=excluded.status,
         updated_at=excluded.updated_at""", (pid, sid, action, now()))
    x("INSERT INTO products_listing_logs(ts,product_id,shop_id,action,operator) VALUES(?,?,?,?,?)",
      (now(), pid, sid, action, operator))


@bp.post("/listing/set")
def listing_set():
    d = request.get_json(force=True)
    pid, sid = int(d.get("product_id") or 0), int(d.get("shop_id") or 0)
    action = d.get("action")
    if action not in ("ON", "OFF"):
        return jsonify(ok=False, msg="action 必须为 ON/OFF")
    if not q("SELECT 1 FROM products WHERE id=?", (pid,), one=True):
        return jsonify(ok=False, msg="商品不存在")
    if not q("SELECT 1 FROM shops WHERE id=?", (sid,), one=True):
        return jsonify(ok=False, msg="店铺不存在")
    _set_listing(pid, sid, action, "admin")
    p = q("SELECT sku FROM products WHERE id=?", (pid,), one=True)
    log_event("products", f"{'上架' if action == 'ON' else '下架'} {p['sku']} @ 店铺#{sid}")
    return jsonify(ok=True)


@bp.post("/listing/batch")
def listing_batch():
    """一键上/下架：某店铺全量或指定商品批量操作。"""
    d = request.get_json(force=True)
    sid, action = int(d.get("shop_id") or 0), d.get("action")
    if action not in ("ON", "OFF"):
        return jsonify(ok=False, msg="action 必须为 ON/OFF")
    shop = q("SELECT * FROM shops WHERE id=?", (sid,), one=True)
    if not shop:
        return jsonify(ok=False, msg="店铺不存在")
    pids = d.get("product_ids") or [r["id"] for r in q("SELECT id FROM products")]
    for pid in pids:
        _set_listing(int(pid), sid, action, "admin")
    log_event("products", f"一键{'上架' if action == 'ON' else '下架'} {len(pids)} 个 SKU @ {shop['code']}")
    return jsonify(ok=True, n=len(pids))


# ---------------------------------------------------------------- CSV 导入导出

CSV_HEADER = ["sku", "name", "category", "cost", "price", "safety_stock", "specs", "spu_code"]


@bp.get("/export.csv")
def export_csv():
    rows = q("""SELECT p.sku,p.name,p.category,p.cost,p.price,p.safety_stock,
                ms.specs_json, sp.code spu_code
                FROM products p LEFT JOIN products_sku ms ON ms.product_id=p.id
                LEFT JOIN products_spu sp ON sp.id=ms.spu_id ORDER BY p.id""")
    buf = io.StringIO()
    w = csv.writer(buf)
    w.writerow(CSV_HEADER)
    for r in rows:
        specs = json.loads(r["specs_json"] or "{}")
        w.writerow([r["sku"], r["name"], r["category"], r["cost"], r["price"], r["safety_stock"],
                    ";".join(f"{k}={v}" for k, v in specs.items()), r["spu_code"] or ""])
    log_event("products", f"导出商品资料 CSV：{len(rows)} 行")
    return Response(buf.getvalue(), mimetype="text/csv; charset=utf-8",
                    headers={"Content-Disposition": "attachment; filename=products.csv"})


@bp.post("/import")
def import_csv():
    """CSV 文本粘贴导入：必填 sku/name/category/price，逐行校验重复与格式，返回逐行结果。
    update_existing=true 时，已存在的 SKU 改为更新资料（价格/成本/安全库存）而不是拒绝。"""
    body = request.get_json(force=True)
    text = (body.get("csv") or "").strip()
    allow_update = bool(body.get("update_existing"))
    if not text:
        return jsonify(ok=False, msg="CSV 内容为空")
    reader = csv.DictReader(io.StringIO(text))
    need = {"sku", "name", "category", "price"}
    fields = set(reader.fieldnames or [])
    if not need.issubset(fields):
        return jsonify(ok=False, msg=f"表头缺少必填列：{','.join(sorted(need - fields))}")
    results, seen, ok_n = [], set(), 0
    for i, row in enumerate(reader, 2):  # 第 1 行是表头
        sku = (row.get("sku") or "").strip().upper()
        name = (row.get("name") or "").strip()
        cat = (row.get("category") or "").strip()
        res = {"line": i, "sku": sku, "ok": False}
        try:
            price = round(float(row.get("price")), 2)
            cost = round(float(row.get("cost") or 0), 2)
            safety = int(row.get("safety_stock") or 20)
        except (TypeError, ValueError):
            results.append(dict(res, msg="price/cost/safety_stock 必须是数字"))
            continue
        exists = q("SELECT id FROM products WHERE sku=?", (sku,), one=True) if sku else None
        if not sku or not name or not cat:
            res["msg"] = "sku/name/category 必填"
        elif price <= 0:
            res["msg"] = "price 必须大于 0"
        elif sku in seen:
            res["msg"] = f"与本文件前面行重复：{sku}"
        elif exists and not allow_update:
            res["msg"] = f"SKU {sku} 已存在，拒绝重复导入"
        elif exists:
            x("UPDATE products SET name=?, category=?, cost=?, price=?, safety_stock=? WHERE id=?",
              (name, cat, cost, price, safety, exists["id"]))
            res.update(ok=True, msg="已存在，更新资料")
            ok_n += 1
        else:
            pid = _create_core_product(sku, name, cat, cost, price, safety)
            specs = {}
            for kv in (row.get("specs") or "").split(";"):
                if "=" in kv:
                    k, v = kv.split("=", 1)
                    specs[k.strip()] = v.strip()
            x("INSERT INTO products_sku(spu_id,product_id,sku,specs_json,created_at) VALUES(0,?,?,?,?)",
              (pid, sku, json.dumps(specs, ensure_ascii=False), now()))
            res.update(ok=True, msg="导入成功")
            ok_n += 1
        seen.add(sku)
        results.append(res)
    log_event("products", f"CSV 导入商品：成功 {ok_n}/{len(results)} 行")
    return jsonify(ok=True, results=results, ok_n=ok_n, total=len(results))


# ---------------------------------------------------------------- 总览卡片 & 结构统计

@bp.get("/stats")
def stats():
    """商品结构统计：一级类目 SKU 分布、品牌 SKU 分布、各店铺映射覆盖率。"""
    total = q("SELECT COUNT(*) n FROM products", one=True)["n"]
    by_cat = []
    for c in _cat_children(0):
        ids, names = _cat_descendants(c["id"])
        ph_i = ",".join("?" * len(ids)) or "0"
        ph_n = ",".join("?" * len(names)) or "''"
        n = q(f"""SELECT COUNT(*) n FROM products p
                  LEFT JOIN products_sku ms ON ms.product_id=p.id
                  LEFT JOIN products_spu sp ON sp.id=ms.spu_id
                  WHERE sp.category_id IN ({ph_i}) OR p.category IN ({ph_n})""",
              ids + names, one=True)["n"]
        by_cat.append({"name": c["name"], "sku_n": n})
    combo_n = q("SELECT COUNT(*) n FROM products WHERE category='组合装'", one=True)["n"]
    if combo_n:
        by_cat.append({"name": "组合装", "sku_n": combo_n})
    by_brand = q("""SELECT b.name, COUNT(k.id) sku_n FROM products_brands b
                    LEFT JOIN products_spu s ON s.brand_id=b.id
                    LEFT JOIN products_sku k ON k.spu_id=s.id
                    GROUP BY b.id ORDER BY sku_n DESC""")
    coverage = []
    for s in q("SELECT id,code,name FROM shops WHERE enabled=1 ORDER BY id"):
        mapped = q("SELECT COUNT(*) n FROM products_mappings WHERE shop_id=?", (s["id"],), one=True)["n"]
        coverage.append({"shop": s["code"], "name": s["name"], "mapped": mapped, "total": total,
                         "pct": round(mapped * 100.0 / total, 1) if total else 0.0})
    return jsonify(total=total, by_cat=by_cat, by_brand=by_brand, coverage=coverage)


@bp.get("/overview")
def overview():
    spu_n = q("SELECT COUNT(*) n FROM products_spu", one=True)["n"]
    sku_n = q("SELECT COUNT(*) n FROM products", one=True)["n"]
    bom_n = q("SELECT COUNT(*) n FROM products_bom", one=True)["n"]
    shops = q("SELECT id FROM shops WHERE enabled=1")
    unmapped_n = q("""SELECT COUNT(*) n FROM products p
                      WHERE (SELECT COUNT(*) FROM products_mappings m WHERE m.product_id=p.id) < ?""",
                   (len(shops),), one=True)["n"]
    expand_n = q("SELECT COUNT(DISTINCT order_item_id) n FROM products_bom_expand", one=True)["n"]
    return jsonify(spu_n=spu_n, sku_n=sku_n, bom_n=bom_n, unmapped_n=unmapped_n,
                   expand_n=expand_n, shop_n=len(shops))


JOBS = [("商品组合装订单展开", 20, _job_expand_bom),
        ("组合装库存预警", 30, _job_combo_alert)]


# ---------------------------------------------------------------- 演示数据

def seed_demo():
    if q("SELECT 1 FROM products_categories LIMIT 1", one=True):
        return
    cats = {}
    tree = {"服饰": {"上装": ["T恤", "卫衣"], "下装": ["牛仔裤"]},
            "家居": {"餐厨": ["杯具"], "香氛": ["蜡烛"]},
            "数码": {"影音": ["耳机"], "充电": ["充电器"]},
            "美妆": {"护肤": ["面膜", "洁面"]}}
    for l1, subs in tree.items():
        id1 = x("INSERT INTO products_categories(parent_id,name,level,created_at) VALUES(0,?,1,?)",
                (l1, now()))
        cats[l1] = id1
        for l2, leaves in subs.items():
            id2 = x("INSERT INTO products_categories(parent_id,name,level,created_at) VALUES(?,?,2,?)",
                    (id1, l2, now()))
            cats[l2] = id2
            for l3 in leaves:
                cats[l3] = x(
                    "INSERT INTO products_categories(parent_id,name,level,created_at) VALUES(?,?,3,?)",
                    (id2, l3, now()))
    for bname, note in [("简研 BASIC", "自有服饰品牌"), ("声动 SOUNDMOVE", "数码音频品牌"),
                        ("暖居 HOMEWARM", "家居生活品牌")]:
        x("INSERT INTO products_brands(name,note,created_at) VALUES(?,?,?)", (bname, note, now()))
    for tname, dims in [
            ("服装标准", [{"name": "颜色", "values": ["白", "黑", "灰"]},
                          {"name": "尺码", "values": ["S", "M", "L", "XL"]}]),
            ("鞋类标准", [{"name": "颜色", "values": ["黑", "棕"]},
                          {"name": "鞋码", "values": ["39", "40", "41", "42", "43"]}]),
            ("食品饮料", [{"name": "口味", "values": ["原味", "低糖"]},
                          {"name": "规格", "values": ["250ml", "500ml"]}])]:
        x("INSERT OR IGNORE INTO products_dim_templates(name,dims_json,created_at) VALUES(?,?,?)",
          (tname, json.dumps(dims, ensure_ascii=False), now()))
    # 给核心 seed 的 8 个 SKU 补规格标注（只写模块表，不动核心 products）
    for sku, specs in [("SKU-T001", {"颜色": "白"}), ("SKU-T002", {"颜色": "黑"}),
                       ("SKU-H101", {"容量": "350ml"}), ("SKU-H102", {"香型": "大豆蜡"}),
                       ("SKU-D201", {"版本": "Pro"}), ("SKU-D202", {"功率": "65W"}),
                       ("SKU-B301", {"规格": "10片"}), ("SKU-B302", {"规格": "120g"})]:
        p = q("SELECT id FROM products WHERE sku=?", (sku,), one=True)
        if p:
            x("""INSERT OR IGNORE INTO products_sku(spu_id,product_id,sku,specs_json,created_at)
                 VALUES(0,?,?,?,?)""", (p["id"], sku, json.dumps(specs, ensure_ascii=False), now()))
    # 平台映射演示：前 4 个核心 SKU 绑到淘宝/京东，留出未映射预警样本
    shops = q("SELECT id,code FROM shops WHERE enabled=1 ORDER BY id LIMIT 2")
    for i, p in enumerate(q("SELECT id,sku FROM products ORDER BY id LIMIT 4"), 1):
        for s in shops:
            x("""INSERT OR IGNORE INTO products_mappings
                 (product_id,shop_id,platform_item_id,platform_sku_id,created_at) VALUES(?,?,?,?,?)""",
              (p["id"], s["id"], f"{s['code']}-ITEM-{651200 + i}", f"{s['code']}-SKU-{i:03d}", now()))
    # 上架状态演示：核心 8 个 SKU 在所有店铺上架，最后一个在首店铺下架
    prods = q("SELECT id FROM products ORDER BY id LIMIT 8")
    all_shops = q("SELECT id FROM shops WHERE enabled=1")
    for p in prods:
        for s in all_shops:
            _set_listing(p["id"], s["id"], "ON", "seed")
    if prods and all_shops:
        _set_listing(prods[-1]["id"], all_shops[0]["id"], "OFF", "seed")
    log_event("products", "商品中心演示数据初始化：10 类目 / 3 品牌 / 规格标注 / 映射与上架状态")


def _ensure_demo_catalog():
    """演示商品目录（1 个多规格 SPU + 2 个组合装）：由调度任务在运行环境首个周期创建。
    刻意不放在 seed_demo 里，避免向核心 products 表新增行影响其他核心流程的既有数据假设。"""
    if get_setting("products_demo_catalog"):
        return
    if not q("SELECT 1 FROM products LIMIT 1", one=True):
        return  # 核心 seed 尚未完成
    if not q("SELECT 1 FROM products_spu WHERE code='SPU-TS10'", one=True) \
            and not q("SELECT 1 FROM products WHERE sku='SPU-TS10-01'", one=True):
        dims = [{"name": "颜色", "values": ["白", "黑"]}, {"name": "尺码", "values": ["S", "M", "L"]}]
        cat = q("SELECT id FROM products_categories WHERE name='T恤'", one=True)
        spu_id = x("""INSERT INTO products_spu(code,name,category_id,brand_id,cost,price,dims_json,created_at)
                      VALUES('SPU-TS10','oversize印花T恤',?,1,22,69.9,?,?)""",
                   (cat["id"] if cat else 0, json.dumps(dims, ensure_ascii=False), now()))
        _gen_skus_for_spu(spu_id, "SPU-TS10", "oversize印花T恤", "T恤", 22, 69.9, dims)
    for name, sku, price, comps in [
            ("纯棉T恤 3件装", "CMB-T3", 129.0, [("SKU-T001", 3)]),
            ("居家香氛杯具套装", "CMB-HOME", 59.9, [("SKU-H101", 1), ("SKU-H102", 1)])]:
        if q("SELECT 1 FROM products WHERE sku=?", (sku,), one=True):
            continue
        pids, cost = [], 0.0
        for csku, qty in comps:
            p = q("SELECT id,cost FROM products WHERE sku=?", (csku,), one=True)
            if not p:
                break
            pids.append((p["id"], qty))
            cost += (p["cost"] or 0) * qty
        else:
            pid = _create_core_product(sku, name, "组合装", round(cost, 2), price, safety=0)
            bid = x("INSERT INTO products_bom(product_id,sku,name,price,created_at) VALUES(?,?,?,?,?)",
                    (pid, sku, name, price, now()))
            for cpid, qty in pids:
                x("INSERT INTO products_bom_items(bom_id,component_product_id,qty) VALUES(?,?,?)",
                  (bid, cpid, qty))
    set_setting("products_demo_catalog", True)
    log_event("products", "演示商品目录就绪：SPU-TS10（6 SKU）+ 组合装 CMB-T3 / CMB-HOME")
