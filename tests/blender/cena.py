"""Monta uma cena mínima e salva como .blend: um cubo que gira, câmera e luz.

Uso: blender -b --factory-startup --python tests/blender/cena.py -- saida.blend [quadros] [amostras] [som]
"""
import math
import sys

import bpy

args = sys.argv[sys.argv.index("--") + 1:]
saida = args[0]
quadros = int(args[1]) if len(args) > 1 else 6
amostras = int(args[2]) if len(args) > 2 else 4
bpy.ops.wm.read_factory_settings(use_empty=True)
cena = bpy.context.scene
cena.render.engine = "CYCLES"
cena.cycles.device = "CPU"
cena.cycles.samples = amostras
cena.cycles.use_denoising = False
cena.render.resolution_x, cena.render.resolution_y, cena.render.resolution_percentage = 96, 54, 100
cena.frame_start, cena.frame_end = 1, quadros

bpy.ops.mesh.primitive_cube_add(size=1.5)
cubo = bpy.context.object
cubo.rotation_euler = (0.4, 0, 0)
cubo.keyframe_insert("rotation_euler", frame=1)
cubo.rotation_euler = (0.4, 0, math.pi / 2)
cubo.keyframe_insert("rotation_euler", frame=quadros)

bpy.ops.object.camera_add(location=(4, -4, 3))
camera = bpy.context.object
camera.rotation_euler = (math.radians(63), 0, math.radians(45))
cena.camera = camera
bpy.ops.object.light_add(type="SUN", location=(2, -2, 5))
bpy.context.object.data.energy = 4

if len(args) > 3:
    editor = cena.sequence_editor_create()
    (editor.strips if hasattr(editor, "strips") else editor.sequences).new_sound("som", args[3], 1, 1)
    cena.render.use_sequencer = False

bpy.ops.wm.save_as_mainfile(filepath=saida, compress=False)
