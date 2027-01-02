import asyncio
import json
from pathlib import Path
from aiohttp import FormData
from aiohttp.test_utils import TestClient, TestServer
import pytest
import app

def payload():
    data = FormData()
    data.add_field("meshes", b"synthetic", filename="part.stl")
    data.add_field("params", json.dumps({"layer_height": .2}))
    return data

def setup(monkeypatch, tmp_path):
    binary = tmp_path / "engine"
    binary.write_text("#!/usr/bin/env python3\nimport time,sys\nfrom pathlib import Path\ntime.sleep(.3)\nPath(sys.argv[sys.argv.index('--output')+1]).write_text(';LAYER_CHANGE\\nG1 X10 Y10 E1\\n')\n")
    binary.chmod(0o755)
    monkeypatch.setattr(app, "PREFLIGHT_BIN", binary)
    monkeypatch.setattr(app, "WORK_DIR", tmp_path / "work")
    monkeypatch.setattr(app, "WORKER_TOKEN", "fixture-token")
    monkeypatch.setattr(app, "MAX_QUEUED", 2)
    app.jobs.clear()

@pytest.mark.asyncio
async def test_private_auth_bounded_queue_and_queued_cancellation(monkeypatch, tmp_path):
    setup(monkeypatch, tmp_path)
    async with TestClient(TestServer(app.create_app())) as client:
        assert (await client.post("/api/slicer/slice", data=payload())).status == 401
        headers = {"X-Service-Token":"fixture-token"}
        first = await (await client.post("/api/slicer/slice", data=payload(), headers=headers)).json()
        second = await (await client.post("/api/slicer/slice", data=payload(), headers=headers)).json()
        assert (await client.post("/api/slicer/slice", data=payload(), headers=headers)).status == 429
        assert (await client.post("/api/slicer/job/"+second["job_id"]+"/cancel", headers=headers)).status == 200
        for _ in range(40):
            result = await (await client.get("/api/slicer/job/"+first["job_id"], headers=headers)).json()
            if result["status"] == "complete": break
            await asyncio.sleep(.025)
        assert result["status"] == "complete"
        result = await (await client.get("/api/slicer/job/"+second["job_id"], headers=headers)).json()
        assert result["status"] == "cancelled"
        assert app.jobs[second["job_id"]].process is None

@pytest.mark.asyncio
async def test_timeout_is_terminal_and_invalid_input_leaves_no_orphan_directory(monkeypatch, tmp_path):
    setup(monkeypatch, tmp_path)
    monkeypatch.setattr(app, "SLICE_TIMEOUT_SECONDS", .01)
    async with TestClient(TestServer(app.create_app())) as client:
        headers = {"X-Service-Token":"fixture-token"}
        data = FormData(); data.add_field("meshes", b"mesh", filename="part.stl"); data.add_field("params", "not-json")
        assert (await client.post("/api/slicer/slice", data=data, headers=headers)).status == 422
        assert list(app.WORK_DIR.iterdir()) == []
        job = await (await client.post("/api/slicer/slice", data=payload(), headers=headers)).json()
        for _ in range(40):
            result = await (await client.get("/api/slicer/job/"+job["job_id"], headers=headers)).json()
            if result["status"] == "error": break
            await asyncio.sleep(.025)
        assert result["status"] == "error" and "timed out" in result["details"]

@pytest.mark.asyncio
async def test_feature_extruders_slice_the_meshes_directly_and_layer_ranges_are_refused(monkeypatch, tmp_path):
    setup(monkeypatch, tmp_path)
    binary = tmp_path / "engine"
    binary.write_text("#!/usr/bin/env python3\nimport sys\nfrom pathlib import Path\nargs=sys.argv[1:]\nout=args[args.index('--output')+1]\nPath(out).with_name('args.txt').write_text('\\n'.join(args))\nPath(out).write_text(';LAYER_CHANGE\\nG1 X10 Y10 E1\\n')\n")
    stl = "solid t\nfacet normal 0 0 1\nouter loop\nvertex 0 0 0\nvertex 10 0 0\nvertex 0 10 1\nendloop\nendfacet\nendsolid t\n"
    def request(params):
        data = FormData()
        data.add_field("meshes", stl.encode(), filename="a.stl"); data.add_field("meshes", stl.encode(), filename="b.stl")
        data.add_field("params", json.dumps(params)); data.add_field("printer_profile_config", json.dumps({"extruderCount": 2}))
        return data
    async with TestClient(TestServer(app.create_app())) as client:
        headers = {"X-Service-Token": "fixture-token"}
        assert {"extruder_selection", "support_extruder", "feature_extruders", "gcode_macros", "support_style", "config_options"} <= set((await (await client.get("/health")).json())["features"])
        assert (await client.get("/api/slicer/settings-catalog")).status == 401, "the catalog is private like the rest"
        catalog = await (await client.get("/api/slicer/settings-catalog", headers=headers)).json()
        assert catalog["options"]["fill_pattern"]["type"] == "enum" and catalog["pages"][0] == {"tab": "print", "title": "Layers and perimeters", "icon": "layers"}
        for bad in ({"support_extruder": 3}, {"extruder_layer_ranges": [{"from_layer": 1, "to_layer": 2, "extruder": 2}]}):
            response = await client.post("/api/slicer/slice", data=request(bad), headers=headers)
            assert response.status == 422 and "extruder" in (await response.json())["error"]
        assert list(app.WORK_DIR.iterdir()) == []
        params = {"print_extruder": 1, "infill_extruder": 2, "enable_support": True, "support_extruder": 2}
        job = await (await client.post("/api/slicer/slice", data=request(params), headers=headers)).json()
        for _ in range(40):
            result = await (await client.get("/api/slicer/job/" + job["job_id"], headers=headers)).json()
            if result["status"] == "complete": break
            await asyncio.sleep(.025)
        assert result["status"] == "complete"
        args = (app.WORK_DIR / job["job_id"] / "args.txt").read_text().splitlines()
        assert [Path(a).name for a in args if a.endswith((".stl", ".3mf"))] == ["model_0.stl", "model_1.stl"], "both meshes are sliced as uploaded, not packed into a 3MF"
        config = (app.WORK_DIR / job["job_id"] / "preflight.ini").read_text()
        for line in ("perimeter_extruder = 1", "infill_extruder = 2", "support_material_extruder = 2", "support_material_interface_extruder = 2"):
            assert line in config


@pytest.mark.asyncio
async def test_coordinated_idex_profiles_post_process_or_fail_the_job(monkeypatch, tmp_path):
    setup(monkeypatch, tmp_path)
    binary = tmp_path / "engine"
    # Fake engine output: G-code from the job's mesh file, so each job can produce its own case.
    binary.write_text("#!/usr/bin/env python3\nimport sys\nfrom pathlib import Path\nargs=sys.argv[1:]\n"
                      "Path(args[args.index('--output')+1]).write_text(Path(args[-1]).read_text())\n")
    good = "G90\nM82\nT0\nG1 Z.3\nG1 X0 Y0\nG1 X5 Y0 E1\nT1\nG92 E0\nG1 X9 Y9 F9000\nG1 X10 Y9 E1\n"
    unsafe = "G90\nM82\nT0\nG1 Z.3\nG1 X0 Y0\nG1 X5 Y0 E1\nT1\nG1 X9 Y9 E2\n"
    def request(gcode, profile):
        data = FormData()
        data.add_field("meshes", gcode.encode(), filename="part.stl")
        data.add_field("params", json.dumps({"layer_height": .2}))
        data.add_field("printer_profile_config", json.dumps(profile))
        return data
    async def finish(client, job):
        for _ in range(80):
            result = await (await client.get("/api/slicer/job/" + job["job_id"], headers=headers)).json()
            if result["status"] in {"complete", "error"}: return result
            await asyncio.sleep(.025)
    headers = {"X-Service-Token": "fixture-token"}
    idex = {"extruderCount": 2, "toolchangeMode": "idex_coordinated"}
    async with TestClient(TestServer(app.create_app())) as client:
        assert "idex_toolchange" in (await (await client.get("/health")).json())["features"]
        for profile, message in (({"extruderCount": 1, "toolchangeMode": "idex_coordinated"}, "exactly two"), ({"toolchangeMode": "magic"}, "Unsupported")):
            response = await client.post("/api/slicer/slice", data=request(good, profile), headers=headers)
            assert response.status == 422 and message in (await response.json())["error"]
        result = await finish(client, await (await client.post("/api/slicer/slice", data=request(good, idex), headers=headers)).json())
        assert result["status"] == "complete" and result["result"]["idex_toolchange"] == {"protocol": 1, "changes": 1, "startup_selections": 1, "repeated_selections": 0}
        gcode = await (await client.get(result["gcode_url"], headers=headers)).text()
        assert "IDEX_TOOLCHANGE TOOL=1 X=9 Y=9 Z=0.3 CLEAR_Z=0.3 ; was T1" in gcode and idex_toolchange_guard() in gcode
        result = await finish(client, await (await client.post("/api/slicer/slice", data=request(good, {"extruderCount": 2}), headers=headers)).json())
        assert "idex_toolchange" not in result["result"], "other printers keep plain tool changes"
        result = await finish(client, await (await client.post("/api/slicer/slice", data=request(unsafe, idex), headers=headers)).json())
        assert result["status"] == "error" and "can't be applied safely: line 8" in result["details"]


@pytest.mark.asyncio
async def test_zoned_profile_processes_downloaded_gcode(monkeypatch, tmp_path):
    setup(monkeypatch, tmp_path)
    binary = tmp_path / "engine"
    binary.write_text("#!/usr/bin/env python3\nimport sys\nfrom pathlib import Path\nargs=sys.argv[1:]\n"
                      "Path(args[args.index('--output')+1]).write_text('M190 S60\\nM83\\nG1 X100 Y100\\nG1 X150 Y100 E1\\nM140 S0\\n')\n")
    data = FormData()
    data.add_field("meshes", b"synthetic", filename="part.stl")
    data.add_field("params", json.dumps({"layer_height": .2}))
    data.add_field("printer_profile_config", json.dumps({"bedZones": {"x": 2, "y": 2}, "buildVolume": {"x": 800, "y": 800, "z": 800}, "gcodeFlavor": "klipper"}))
    headers = {"X-Service-Token": "fixture-token"}
    async with TestClient(TestServer(app.create_app())) as client:
        assert "bed_zones" in (await (await client.get("/health")).json())["features"]
        response = await client.post("/api/slicer/slice", data=data, headers=headers)
        assert response.status == 200
        job = await response.json()
        for _ in range(80):
            result = await (await client.get("/api/slicer/job/" + job["job_id"], headers=headers)).json()
            if result["status"] in {"complete", "error"}:
                break
            await asyncio.sleep(.025)
        assert result["status"] == "complete", result
        assert result["result"]["bed_zones"] == {"total": 4, "heated": [1]}
        gcode = await (await client.get(result["gcode_url"], headers=headers)).text()
        assert "M190 S60 T1\n" in gcode
        for zone in (2, 3, 4):
            assert f"M140 S0 T{zone}\n" in gcode
        assert "M140 S0\n" in gcode


@pytest.mark.asyncio
async def test_zoned_profile_reports_opaque_start_macro_fallback(monkeypatch, tmp_path):
    setup(monkeypatch, tmp_path)
    source = "M190 S60\nSTART_PRINT BED_TEMP=60\nM83\nG1 X100 Y100\nG1 X150 Y100 E1\nM140 S0\n"
    binary = tmp_path / "engine"
    binary.write_text("#!/usr/bin/env python3\nimport sys\nfrom pathlib import Path\nargs=sys.argv[1:]\n"
                      f"Path(args[args.index('--output')+1]).write_text({source!r})\n")
    data = FormData()
    data.add_field("meshes", b"synthetic", filename="part.stl")
    data.add_field("params", json.dumps({"layer_height": .2}))
    data.add_field("printer_profile_config", json.dumps({"bedZones": {"x": 2, "y": 2}, "buildVolume": {"x": 800, "y": 800, "z": 800}, "gcodeFlavor": "klipper"}))
    async with TestClient(TestServer(app.create_app())) as client:
        headers = {"X-Service-Token": "fixture-token"}
        response = await client.post("/api/slicer/slice", data=data, headers=headers)
        assert response.status == 200
        job = await response.json()
        for _ in range(80):
            result = await (await client.get("/api/slicer/job/" + job["job_id"], headers=headers)).json()
            if result["status"] in {"complete", "error"}:
                break
            await asyncio.sleep(.025)
        assert result["status"] == "complete", result
        zones = result["result"]["bed_zones"]
        assert zones["heated"] == [1, 2, 3, 4]
        assert "START_PRINT" in zones["reason"]
        gcode = await (await client.get(result["gcode_url"], headers=headers)).text()
        assert gcode == source


def idex_toolchange_guard():
    import idex_toolchange
    return idex_toolchange.GUARD
