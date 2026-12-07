import threading
import time
from apps.executor_service.pool_manager import SandboxPoolManager


def main():
    pool = SandboxPoolManager(pool_size=2)
    pool.start()
    try:
        # 1. Chunk 1 on Conv A & Conv B
        r_a1 = pool.execute_for_session(
            "conv-docker-A",
            "import geopandas as gpd\nfrom shapely.geometry import Point\ngdf = gpd.GeoDataFrame({'id': [1]}, geometry=[Point(0, 0)], crs='EPSG:4326')",
            turn_id="turn-0",
        )
        r_b1 = pool.execute_for_session(
            "conv-docker-B",
            "import geopandas as gpd\nfrom shapely.geometry import Point\ngdf = gpd.GeoDataFrame({'id': [2, 3]}, geometry=[Point(1, 1), Point(2, 2)], crs='EPSG:4326')",
            turn_id="turn-0",
        )
        assert r_a1["container_slot"] == 0 and r_b1["container_slot"] == 1

        # 2. Simultaneous execution across Container 0 and Container 1
        results = {}

        def run_timed(cid, expr):
            code = (
                "import time\n"
                "t0 = time.time()\n"
                "time.sleep(0.5)\n"
                "t1 = time.time()\n"
                f"print(f'{{t0:.4f}},{{t1:.4f}},{{{expr}}}')\n"
            )
            results[cid] = pool.execute_for_session(cid, code, turn_id="turn-1")

        t1 = threading.Thread(target=run_timed, args=("conv-docker-A", "len(gdf)"))
        t2 = threading.Thread(target=run_timed, args=("conv-docker-B", "len(gdf)"))
        t1.start()
        t2.start()
        t1.join()
        t2.join()

        a_t0, a_t1, a_len = results["conv-docker-A"]["stdout"].strip().split(",")
        b_t0, b_t1, b_len = results["conv-docker-B"]["stdout"].strip().split(",")

        assert a_len == "1" and b_len == "2", "Persistent GeoDataFrames must remain isolated"
        assert max(float(a_t0), float(b_t0)) < min(float(a_t1), float(b_t1)), (
            "Container 0 and Container 1 execution intervals must overlap!"
        )
        print("PASS: Real dual-container simultaneous execution + persistent state verified!")
        print(f"  Container 0 (Conv A): [{a_t0} -> {a_t1}], len(gdf)={a_len}")
        print(f"  Container 1 (Conv B): [{b_t0} -> {b_t1}], len(gdf)={b_len}")
    finally:
        pool.stop()


if __name__ == "__main__":
    main()
