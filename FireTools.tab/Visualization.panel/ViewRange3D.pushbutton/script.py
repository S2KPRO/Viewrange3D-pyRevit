# -*- coding: utf-8 -*-
__persistentengine__ = True
import os
from System import Action

from pyrevit import forms, revit
from pyrevit.revit import dc3dserver
from Autodesk.Revit.DB import (
    XYZ, ColorWithTransparency, PlanViewPlane, PlanViewRange,
    View3D, ViewPlan, ViewType, ElementId, BuiltInParameter,
    UnitUtils, UnitTypeId, FilteredElementCollector, Transaction
)
from Autodesk.Revit.UI import ExternalEvent, IExternalEventHandler


# Color palette (R, G, B) matching the UI sliders
PLANE_COLORS = {
    "top":    (25, 118, 210),   # Blue
    "cut":    (211, 47, 47),    # Red
    "bottom": (46, 125, 50),    # Green
    "depth":  (239, 108, 0),    # Orange
}

# Tiny Z-offsets to prevent Z-fighting when two planes share the same elevation
Z_NUDGE = {
    "top":    0.002,
    "cut":    0.001,
    "bottom": 0.000,
    "depth": -0.001,
}


def ft_to_mm(val_ft):
    return UnitUtils.ConvertFromInternalUnits(val_ft, UnitTypeId.Millimeters)


def mm_to_ft(val_mm):
    return UnitUtils.ConvertToInternalUnits(val_mm, UnitTypeId.Millimeters)


def build_plane_meshes(bounds, plane_z):
    """Build pyRevit dc3dserver Mesh objects for the 4 view range planes."""
    if not bounds or not plane_z:
        return []

    min_x, min_y, max_x, max_y = bounds
    meshes = []
    normal_up = XYZ.BasisZ

    for key, z_val in plane_z.items():
        r, g, b = PLANE_COLORS[key]
        z = z_val + Z_NUDGE[key]

        p0 = XYZ(min_x, min_y, z)
        p1 = XYZ(max_x, min_y, z)
        p2 = XYZ(max_x, max_y, z)
        p3 = XYZ(min_x, max_y, z)

        fill_color = ColorWithTransparency(r, g, b, 175)
        edge_color = ColorWithTransparency(r, g, b, 0)

        triangles = [
            dc3dserver.Triangle(p0, p1, p2, normal_up, fill_color),
            dc3dserver.Triangle(p0, p2, p3, normal_up, fill_color),
        ]
        edges = [
            dc3dserver.Edge(p0, p1, edge_color),
            dc3dserver.Edge(p1, p2, edge_color),
            dc3dserver.Edge(p2, p3, edge_color),
            dc3dserver.Edge(p3, p0, edge_color),
        ]
        meshes.append(dc3dserver.Mesh(edges, triangles))

    return meshes


class RevitActionHandler(IExternalEventHandler):
    """Safely executes Revit API calls triggered from the Modeless WPF window."""

    def __init__(self):
        self.pending_action = None

    def Execute(self, uiapp):
        if self.pending_action:
            action = self.pending_action
            self.pending_action = None
            try:
                action(uiapp)
            except Exception as ex:
                forms.alert("Error: {}".format(ex), title="View Range Visualizer")

    def GetName(self):
        return "ViewRangeVisualizerActionHandler"


class ViewRangeWindow(forms.WPFWindow):

    def __init__(self, xaml_path):
        forms.WPFWindow.__init__(self, xaml_path)
        self.uidoc = revit.uidoc
        self.doc = revit.doc

        # Use pyRevit's built-in DirectContext3D server
        self.server = dc3dserver.Server(
            uidoc=self.uidoc,
            name="ViewRangeVisualizerServer",
            description="Visualizes Plan View Range planes in 3D."
        )

        self.handler = RevitActionHandler()
        self.ext_event = ExternalEvent.Create(self.handler)

        self.target_3d = None
        self.source_plan = None
        self.bounds = None
        self.plane_z = {}
        self.base_elevations = {}
        self.unlimited_flags = {}
        self._suppress_slider = False

        self._load_3d_views()
        self._wire_events()

    def _ui(self, func):
        """Safely update WPF controls from inside an ExternalEvent callback."""
        self.Dispatcher.Invoke(Action(func))

    def _run_in_revit(self, func):
        self.handler.pending_action = func
        self.ext_event.Raise()

    def _load_3d_views(self):
        views_3d = [
            v for v in FilteredElementCollector(self.doc).OfClass(View3D)
            if not v.IsTemplate
        ]
        views_3d.sort(key=lambda v: v.Name)
        self.cmb_3d_views.ItemsSource = views_3d
        if views_3d:
            default_idx = 0
            for i, v in enumerate(views_3d):
                if v.Name == "{3D}":
                    default_idx = i
                    break
            self.cmb_3d_views.SelectedIndex = default_idx
            self.target_3d = views_3d[default_idx]
            self.txt_target_status.Text = "Target 3D view: {}".format(self.target_3d.Name)

    def _wire_events(self):
        self.btn_set_target.Click += lambda s, e: self._set_target_view()
        self.btn_open_view.Click += lambda s, e: self._open_target_view()
        self.btn_visualize.Click += lambda s, e: self._visualize_active_plan()
        self.btn_apply.Click += lambda s, e: self._apply_view_range()
        self.btn_clear.Click += lambda s, e: self._clear_visualization()

        self.sld_top.ValueChanged += lambda s, e: self._on_slider_changed("top", self.sld_top, self.lbl_top)
        self.sld_cut.ValueChanged += lambda s, e: self._on_slider_changed("cut", self.sld_cut, self.lbl_cut)
        self.sld_bottom.ValueChanged += lambda s, e: self._on_slider_changed("bottom", self.sld_bottom, self.lbl_bottom)
        self.sld_depth.ValueChanged += lambda s, e: self._on_slider_changed("depth", self.sld_depth, self.lbl_depth)

        self.Closed += self._on_closed

    def _set_target_view(self):
        sel = self.cmb_3d_views.SelectedItem
        if sel:
            self.target_3d = sel
            self.txt_target_status.Text = "Target 3D view: {}".format(sel.Name)

    def _open_target_view(self):
        if not self.target_3d:
            self.txt_status.Text = "Select a target 3D view first."
            return
        v3d = self.target_3d
        self._run_in_revit(lambda uiapp: uiapp.ActiveUIDocument.RequestViewChange(v3d))
        self.txt_status.Text = "Switched to 3D view: {}".format(v3d.Name)

    def _get_xy_bounds(self, plan_view):
        if self.target_3d and self.target_3d.IsSectionBoxActive:
            sb = self.target_3d.GetSectionBox()
            tr = sb.Transform
            p1 = tr.OfPoint(sb.Min)
            p2 = tr.OfPoint(sb.Max)
            return (min(p1.X, p2.X), min(p1.Y, p2.Y), max(p1.X, p2.X), max(p1.Y, p2.Y))

        if plan_view.CropBoxActive:
            cb = plan_view.CropBox
            return (cb.Min.X, cb.Min.Y, cb.Max.X, cb.Max.Y)

        return (-50.0, -50.0, 50.0, 50.0)

    def _resolve_plane_elevation(self, doc, plan_view, vr, plane_enum):
        lvl_id = vr.GetLevelId(plane_enum)
        offset_ft = vr.GetOffset(plane_enum)

        if lvl_id == PlanViewRange.Unlimited:
            base_ft = plan_view.GenLevel.ProjectElevation if plan_view.GenLevel else 0.0
            return base_ft, offset_ft, True
        elif lvl_id == PlanViewRange.Current or lvl_id == ElementId.InvalidElementId:
            base_ft = plan_view.GenLevel.ProjectElevation if plan_view.GenLevel else 0.0
            return base_ft, offset_ft, False
        else:
            lvl = doc.GetElement(lvl_id)
            base_ft = lvl.ProjectElevation if lvl else 0.0
            return base_ft, offset_ft, False

    def _visualize_active_plan(self):
        def _read_and_draw(uiapp):
            uidoc = uiapp.ActiveUIDocument
            doc = uidoc.Document
            active = uidoc.ActiveView

            if not isinstance(active, ViewPlan):
                self._ui(lambda: setattr(
                    self.txt_status, "Text",
                    "Please activate a Floor Plan or Ceiling Plan first."
                ))
                return

            vr = active.GetViewRange()
            is_rcp = (active.ViewType == ViewType.CeilingPlan)
            bounds = self._get_xy_bounds(active)

            plane_defs = [
                ("top",    PlanViewPlane.TopClipPlane),
                ("cut",    PlanViewPlane.CutPlane),
                ("bottom", PlanViewPlane.BottomClipPlane),
                ("depth",  PlanViewPlane.ViewDepthPlane),
            ]

            plane_z = {}
            base_elevs = {}
            unlim_flags = {}
            offsets_mm = {}

            for key, p_enum in plane_defs:
                if key == "bottom" and is_rcp:
                    continue
                base_ft, off_ft, is_unlim = self._resolve_plane_elevation(doc, active, vr, p_enum)
                base_elevs[key] = base_ft
                unlim_flags[key] = is_unlim
                plane_z[key] = base_ft + off_ft
                offsets_mm[key] = round(ft_to_mm(off_ft))

            self.source_plan = active
            self.bounds = bounds
            self.plane_z = plane_z
            self.base_elevations = base_elevs
            self.unlimited_flags = unlim_flags

            self.server.meshes = build_plane_meshes(bounds, plane_z)
            uidoc.UpdateAllOpenViews()

            def _update_ui():
                self._suppress_slider = True
                self.txt_source_plan.Text = "Source plan: {}".format(active.Name)

                ui_map = [
                    ("top",    self.sld_top,    self.lbl_top),
                    ("cut",    self.sld_cut,    self.lbl_cut),
                    ("bottom", self.sld_bottom, self.lbl_bottom),
                    ("depth",  self.sld_depth,  self.lbl_depth),
                ]
                for key, slider, label in ui_map:
                    if key == "bottom" and is_rcp:
                        slider.IsEnabled = False
                        label.Text = "N/A (RCP)"
                        continue
                    slider.IsEnabled = True
                    off_mm = offsets_mm[key]
                    if off_mm > slider.Maximum:
                        slider.Maximum = off_mm + 2000
                    if off_mm < slider.Minimum:
                        slider.Minimum = off_mm - 2000
                    slider.Value = off_mm
                    label.Text = "Unlimited" if unlim_flags[key] else "{} mm".format(int(off_mm))

                self._suppress_slider = False
                self.txt_status.Text = "Visualizing View Range for '{}'.".format(active.Name)

            self._ui(_update_ui)

        self._run_in_revit(_read_and_draw)

    def _on_slider_changed(self, key, slider, label):
        if self._suppress_slider or not self.bounds:
            return
        if self.unlimited_flags.get(key, False):
            return

        val_mm = round(slider.Value)
        label.Text = "{} mm".format(int(val_mm))
        self.plane_z[key] = self.base_elevations[key] + mm_to_ft(val_mm)
        self.txt_status.Text = "Moving the {} visualization plane...".format(key.capitalize())

        def _redraw(uiapp):
            self.server.meshes = build_plane_meshes(self.bounds, self.plane_z)
            uiapp.ActiveUIDocument.UpdateAllOpenViews()

        self._run_in_revit(_redraw)

    def _apply_view_range(self):
        if not self.source_plan:
            self.txt_status.Text = "No source plan loaded."
            return

        plan = self.source_plan
        offsets = {
            "top":    mm_to_ft(round(self.sld_top.Value)),
            "cut":    mm_to_ft(round(self.sld_cut.Value)),
            "bottom": mm_to_ft(round(self.sld_bottom.Value)),
            "depth":  mm_to_ft(round(self.sld_depth.Value)),
        }

        def _commit(uiapp):
            doc = uiapp.ActiveUIDocument.Document
            is_rcp = (plan.ViewType == ViewType.CeilingPlan)

            if plan.ViewTemplateId != ElementId.InvalidElementId:
                tmpl = doc.GetElement(plan.ViewTemplateId)
                vr_param_id = ElementId(BuiltInParameter.PLAN_VIEW_RANGE)
                if vr_param_id not in tmpl.GetNonControlledTemplateParameterIds():
                    self._ui(lambda: setattr(
                        self.txt_status, "Text",
                        "Blocked: View Range is controlled by template '{}'.".format(tmpl.Name)
                    ))
                    return

            with Transaction(doc, "Update View Range from 3D Visualizer") as t:
                t.Start()
                vr = plan.GetViewRange()
                if not self.unlimited_flags.get("top"):
                    vr.SetOffset(PlanViewPlane.TopClipPlane, offsets["top"])
                vr.SetOffset(PlanViewPlane.CutPlane, offsets["cut"])
                if not is_rcp and not self.unlimited_flags.get("bottom"):
                    vr.SetOffset(PlanViewPlane.BottomClipPlane, offsets["bottom"])
                if not self.unlimited_flags.get("depth"):
                    vr.SetOffset(PlanViewPlane.ViewDepthPlane, offsets["depth"])
                plan.SetViewRange(vr)
                t.Commit()

            uiapp.ActiveUIDocument.UpdateAllOpenViews()
            self._ui(lambda: setattr(
                self.txt_status, "Text",
                "Applied new View Range to '{}'.".format(plan.Name)
            ))

        self._run_in_revit(_commit)

    def _clear_visualization(self):
        def _clear(uiapp):
            self.server.meshes = []
            uiapp.ActiveUIDocument.UpdateAllOpenViews()
            self._ui(lambda: setattr(self.txt_status, "Text", "Visualization cleared."))

        self._run_in_revit(_clear)

    def _on_closed(self, sender, args):
        def _cleanup(uiapp):
            try:
                self.server.meshes = []
                self.server.remove_server()
                uiapp.ActiveUIDocument.UpdateAllOpenViews()
            except Exception:
                pass

        self._run_in_revit(_cleanup)


if __name__ == "__main__":
    xaml_file = os.path.join(os.path.dirname(__file__), "ui.xaml")
    win = ViewRangeWindow(xaml_file)
    win.show()
