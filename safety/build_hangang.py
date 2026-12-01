"""서울 한강공원 영역을 /safety가 읽을 파일(한강공원.geojson)로 저장합니다. 한 번만 실행하면 됩니다 (약 20초).
한강공원은 공원 조명(한강사업본부)이 있지만 보안등 자료에 없어 '적음'으로 잘못 나와서, 이 영역 안은 '자료없음'으로 판정합니다 (#39).
원본은 OSRM과 같은 osrm/south-korea-latest.osm.pbf. GDAL OSM 드라이버가 임시 파일을 쓰므로 쓰기 가능한 폴더에서 실행
사전 준비: pip install geopandas (pyogrio에 GDAL 포함)
사용 (safety/ 폴더에서): python build_hangang.py [pbf 경로]
2026-12-01: 서울 11곳 중 9곳 (잠실·강서는 OSM에 공원 영역이 없음)"""
import sys
import geopandas as gpd
import pyogrio

PBF = sys.argv[1] if len(sys.argv) > 1 else "../osrm/south-korea-latest.osm.pbf"
OUT = "한강공원.geojson"

if __name__ == "__main__":
    seoul = gpd.read_file("서울_구경계.geojson").to_crs(5179).union_all()
    g = pyogrio.read_dataframe(PBF, layer="multipolygons", bbox=(126.76, 37.41, 127.19, 37.72),
                               where="name LIKE '%한강공원%'", columns=["name", "leisure", "landuse"]).to_crs(5179)
    g = g[(g["leisure"] == "park") | (g["landuse"] == "grass")]       # 광장·족구장 같은 작은 시설 제외
    g = g[g.intersects(seoul)].dissolve("name").reset_index()[["name", "geometry"]]   # 서울 밖(미사 등) 제외, 이름별로 합침
    g.to_crs(4326).to_file(OUT, driver="GeoJSON")
    print(f"{len(g)}곳 → {OUT}:", ", ".join(f"{n} {a / 1e6:.2f}km²" for n, a in zip(g["name"], g.area)))
