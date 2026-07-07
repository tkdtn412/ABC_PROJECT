"""
로컬 product.db 에서 CCTV 의 HLS(.m3u8) URL 을 꺼내 목록으로 보여준다.
정체분류 데모(congestion_demo.py)의 --source 에 넣을 URL 을 찾는 용도.

실행:
    python list_cctv_streams.py
    python list_cctv_streams.py --db ../../data/product.db
"""
import argparse
import json
import sqlite3


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--db", default="../../data/product.db",
                    help="operator product.db 경로")
    args = ap.parse_args()

    conn = sqlite3.connect(args.db)
    conn.row_factory = sqlite3.Row
    rows = conn.execute(
        "SELECT * FROM operator_records WHERE kind='cctv' "
        "ORDER BY title ASC").fetchall()

    found = 0
    for r in rows:
        data = json.loads(r["data_json"]) if r["data_json"] else {}
        hls = data.get("hls_url") or ""
        if not hls:
            continue
        found += 1
        print(f"- {r['title']:<20} {hls}")
    conn.close()

    if found == 0:
        print("이 DB 에는 hls_url 이 있는 CCTV 레코드가 없습니다.")
        print("→ 운영 대시보드(브라우저) DevTools > Network 에서 .m3u8 URL 을 복사하거나,")
        print("  Supabase cctv_stream_endpoints 테이블의 endpoint_ref 를 확인하세요.")
    else:
        print(f"\n총 {found} 개. 위 URL 하나를 골라 아래처럼 실행:")
        print('  python congestion_demo.py --source "<위 .m3u8 URL>"')


if __name__ == "__main__":
    main()
