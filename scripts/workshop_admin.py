"""本地工坊管理工具。list 查看路线，delete <ID> 下架指定路线。"""
import argparse
import os
from pathlib import Path
import sys
from urllib.parse import urlencode

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from ap_map_overlay import workshop_client as workshop


def get_key(args):
    key = args.key
    if not key and args.key_file is None:
        key = os.environ.get("XINGTU_ADMIN_KEY")
    if not key:
        path = args.key_file or Path(__file__).with_name("workshop_admin.key")
        try:
            key = path.read_text(encoding="utf-8-sig").strip()
        except (OSError, UnicodeError):
            raise ValueError("请通过 --key、--key-file 或 XINGTU_ADMIN_KEY 提供管理密钥") from None
    if not key or not key.isascii() or not key.isprintable():
        raise ValueError("管理密钥格式无效")
    return key


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("action", choices=("list", "delete"))
    parser.add_argument("route_id", nargs="?", help="待下架的路线 ID")
    parser.add_argument("--url", help="工坊基址，默认读取 AP_WORKSHOP_API_URL")
    parser.add_argument("--key", help="管理密钥，也可使用 XINGTU_ADMIN_KEY")
    parser.add_argument("--key-file", type=Path, help="密钥文件，默认可读取脚本旁的 workshop_admin.key")
    parser.add_argument("--page", type=int, default=1, help="列表页码，每页 20 条")
    args = parser.parse_args(argv)
    try:
        url = workshop.service_url(args.url or os.environ.get("AP_WORKSHOP_API_URL"))
        if not url:
            raise ValueError("请通过 --url 或 AP_WORKSHOP_API_URL 指定工坊基址")
        if args.action == "delete":
            identifier = workshop.route_id(args.route_id)
            workshop.request_json("DELETE", f"{url}/api/workshop/routes/{identifier}",
                                  headers={"X-Admin-Key": get_key(args)})
            print(f"已下架路线 {identifier}")
        else:
            if args.route_id or args.page < 1:
                raise ValueError("请使用 list --page <正整数> 查看路线")
            query = urlencode(dict(area="all", tag="all", q="", sort="latest", page=args.page, limit=20))
            result = workshop.request_json("GET", f"{url}/v1/workshop/routes?{query}")
            for row in result["items"]:
                columns = [str(row[k]) for k in ("id", "title", "area_name", "author", "downloads")]
                print("  ".join("".join(c for c in cell if c.isprintable()) for cell in columns))
            print(f"第 {args.page} 页，共 {result['total']} 条路线")
            if result["has_more"]:
                print(f"下一页使用 list --page {args.page + 1}")
    except (workshop.WorkshopError, ValueError) as exc:
        print(str(exc), file=sys.stderr)
        return 1
    except (KeyError, TypeError):
        print("工坊返回的列表格式无效", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
