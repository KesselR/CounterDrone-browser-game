"""Cycles für die Panzer-Skripte einrichten: Metal-GPU, sonst CPU."""
import bpy


def setup_cycles(scene):
    scene.render.engine = "CYCLES"
    scene.cycles.device = "CPU"
    try:
        prefs = bpy.context.preferences.addons["cycles"].preferences
        prefs.compute_device_type = "METAL"
        prefs.refresh_devices()
        for dev in prefs.devices:
            dev.use = dev.type == "METAL"
            if dev.use:
                scene.cycles.device = "GPU"
    except Exception as exc:  # noqa: BLE001 – ohne GPU auf der CPU rechnen
        print("Cycles-GPU nicht verfügbar:", exc)
