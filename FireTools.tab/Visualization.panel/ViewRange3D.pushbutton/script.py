# -*- coding: utf-8 -*-
import os
import clr
from System import Guid
from System.Collections.Generic import List

from pyrevit import forms, revit, DB, UI
from Autodesk.Revit.DB import (
    XYZ, Outline, ColorWithTransparency, PlanViewPlane, PlanViewRange,
    View3D, ViewPlan, ViewType, ElementId, BuiltInParameter,
    UnitUtils, UnitTypeId, FilteredElementCollector, Transaction
)
from Autodesk.Revit.DB.DirectContext3D import (
    IDirectContext3DServer, DrawContext, VertexFormat, VertexFormatBits,
    VertexBuffer, IndexBuffer, VertexPositionColored, IndexTriangle,
    IndexLine, EffectInstance, PrimitiveType
)
from Autodesk.Revit.DB.ExternalService import (
    ExternalServiceRegistry, ExternalServices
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


class ViewRangeDC3DServer(IDirectContext3DServer):
    """Renders 4 semi-transparent horizontal planes with crisp borders in a target 3D view."""

    def __init__(self):
        self._guid = Guid.NewGuid()
        self.is_active = False
        self.target_view_id = None
        self.bounds = None          # (min_x, min_y, max_x, max_y)
        self.plane_z = {}           # {"top": z_ft, "cut": z_ft, ...}

    # --- Required IExternalServer / IDirectContext3DServer methods ---
    def GetServerId(self):
        return self._guid

    def GetServiceId(self):
        return ExternalServices.BuiltInExternalServices.DirectContext3DService

    def GetName(self):
        return "ViewRangeVisualizerServer"

    def GetVendorId(self):
        return "CUSTOM"

    def GetDescription(self):
        return "Visualizes Plan View Range planes in 3D."

    def GetApplicationId(self):
        return ""

    def GetSourceId(self):
        return ""

    def UsesHandles(self):
        return False

    def UseInTransparentPass(self, dBView):
        return True

    def CanExecute(self, dBView):
        if not self.is_active or not self.bounds or not self.plane_z:
            return False
        if self.target_view_id is None:
            return isinstance(dBView, View3D)
        return dBView.Id == self.target_view_id

    def GetBoundingBox(self, dBView):
        if not self.bounds or not self.plane_z:
            return Outline(XYZ.Zero, XYZ.Zero)
        min_x, min_y, max_x, max_y = self.bounds
        zs = list(self.plane_z.values())
        return Outline(
            XYZ(min_x, min_y, min(zs) - 1.0),
            XYZ(max_x, max_y, max(zs) + 1.0)
        )

    def RenderScene(self, dBView, displayStyle):
        if not self.is_active or not self.bounds or not self.plane_z:
            return

        min_x, min_y, max_x, max_y = self.bounds
        is_transparent = DrawContext.IsTransparentPass()

        v_format = VertexFormat(VertexFormatBits.PositionColored)
        effect = EffectInstance(VertexFormatBits.PositionColored)

        for key, z_val in self.plane_z.items():
            r, g, b = PLANE_COLORS[key]
            z = z_val + Z_NUDGE[key]
            pts = [
                XYZ(min_x, min_y, z),
                XYZ(max_x, min_y, z),
                XYZ(max_x, max_y, z),
                XYZ(min_x, max_y, z),
            ]

            if is_transparent:
                self._draw_quad(pts, ColorWithTransparency(r, g, b, 175), v_format, effect)
            else:
                self._draw_outline(pts, ColorWithTransparency(r, g, b, 0), v_format, effect)

    def _draw_quad(self, pts, color, v_format, effect):
        v_size = VertexPositionColored.GetSizeInFloats() * 4
        i_size = IndexTriangle.GetSizeInShortInts() * 2

        vb = VertexBuffer(v_size)
        vb.Map(v_size)
        v_stream = vb.GetVertexStreamPositionColored()
        for pt in pts:
            v_stream.AddVertex(VertexPositionColored(pt, color))
        vb.Unmap()

        ib = IndexBuffer(i_size)
        ib.Map(i_size)
        i_stream = ib.GetIndexStreamTriangle()
        i_stream.AddTriangle(IndexTriangle(0, 1, 2))
        i_stream.AddTriangle(IndexTriangle(0, 2, 3))
        ib.Unmap()

        DrawContext.FlushBuffer(
            vb, 4, ib, 6, v_format, effect, PrimitiveType.TriangleList, 0, 2
        )

    def _draw_outline(self, pts, color, v_format, effect):
        v_size = VertexPositionColored.GetSizeInFloats() * 4
        i_size = IndexLine.GetSizeInShortInts() * 4

        vb = VertexBuffer(v_size)
        vb.Map(v_size)
        v_stream = vb.GetVertexStreamPositionColored()
        for pt in pts:
            v_stream.AddVertex(VertexPositionColored(pt, color))
        vb.Unmap()

        ib = IndexBuffer(i_size)
        ib.Map(i_size)
        i_stream = ib.GetIndexStreamLine()
        i_stream.AddLine(IndexLine(0, 1))
        i_stream.AddLine(IndexLine(1, 2))
        i_stream.AddLine(IndexLine(2, 3))
        i_stream.AddLine(IndexLine(3, 0))
        ib.Unmap()

        DrawContext.FlushBuffer(
            vb, 4, ib, 8, v_format, effect, PrimitiveType.LineList, 0, 4
        )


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

        self.server = ViewRangeDC3DServer()
        self._register_server()

        self.handler = RevitActionHandler()
        self.ext_event = ExternalEvent.Create(self.handler)

        self.target_3d = None
        self.source_plan = None
        self.base_elevations = {}   # {"top": base_ft, ...}
        self.unlimited_flags = {}   # {"top": bool, ...}
        self._suppress_slider = False

        self._load_3d_views()
        self._wire_events()

    def _register_server(self):
        service = ExternalServiceRegistry.GetService(
            ExternalServices.BuiltInExternalServices.DirectContext3DService
        )
        service.AddServer(self.server)
        active = List[Guid](service.GetActiveServerIds())
        active.Add(self.server.GetServerId())
        service.SetActiveServers(active)

    def _unregister_server(self):
        service = ExternalServiceRegistry.GetService(
            ExternalServices.BuiltInExternalServices.DirectContext3DService
        )
        active = List[Guid]([
            sid for sid in service.GetActiveServerIds()
            if sid != self.server.GetServerId()
        ])
        service.SetActiveServers(active)
        service.RemoveServer(self.server.GetServerId())

    def _load_3d_views(self):
        views_3d = [
            v for v in FilteredElementCollector(self.doc).OfClass(View3D)
            if not v.IsTemplate
        ]
        views_3d.sort(key=lambda v: v.Name)
        self.cmb_3d_views.ItemsSource = views_3d
        if views_3d:
            # Prefer default "{3D}" if present
            default_idx = 0
            for i, v in enumerate(views_3d):
                if v.Name == "{3D}":
                    default_idx = i
                    break
            self.cmb_3d_views.SelectedIndex = default_idx
            self._set_target_view()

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

    def _run_in_revit(self, func):
        self.handler.pending_action = func
        self.ext_event.Raise()

    def _set_target_view(self):
        sel = self.cmb_3d_views.SelectedItem
        if sel:
            self.target_3d = sel
            self.server.target_view_id = sel.Id
            self.txt_target_status.Text = "Target 3D view: {}".format(sel.Name)
            self._run_in_revit(lambda uiapp: uiapp.ActiveUIDocument.UpdateAllOpenViews())

    def _open_target_view(self):
        if not self.target_3d:
            self.txt_status.Text = "Select a target 3D view first."
            return
        v3d = self.target_3d
        self._run_in_revit(lambda uiapp: uiapp.ActiveUIDocument.RequestViewChange(v3d))
        self.txt_status.Text = "Switched to 3D view: {}".format(v3d.Name)

    def _get_xy_bounds(self, plan_view):
        # 1. Use target 3D view's Section Box if active
        if self.target_3d and self.target_3d.IsSectionBoxActive:
            sb = self.target_3d.GetSectionBox()
            tr = sb.Transform
            p1 = tr.OfPoint(sb.Min)
            p2 = tr.OfPoint(sb.Max)
            return (min(p1.X, p2.X), min(p1.Y, p2.Y), max(p1.X, p2.X), max(p1.Y, p2.Y))

        # 2. Fallback to Plan View Crop Box
        if plan_view.CropBoxActive:
            cb = plan_view.CropBox
            return (cb.Min.X, cb.Min.Y, cb.Max.X, cb.Max.Y)

        # 3. Fallback default footprint (100 ft x 100 ft around origin)
        return (-50.0, -50.0, 50.0, 50.0)

    def _resolve_plane_elevation(self, plan_view, vr, plane_enum):
        lvl_id = vr.GetLevelId(plane_enum)
        offset_ft = vr.GetOffset(plane_enum)

        if lvl_id == PlanViewRange.Unlimited:
            base_ft = plan_view.GenLevel.ProjectElevation if plan_view.GenLevel else 0.0
            return base_ft, offset_ft, True
        elif lvl_id == PlanViewRange.Current or lvl_id == ElementId.InvalidElementId:
            base_ft = plan_view.GenLevel.ProjectElevation if plan_view.GenLevel else 0.0
            return base_ft, offset_ft, False
        else:
            lvl = self.doc.GetElement(lvl_id)
            base_ft = lvl.ProjectElevation if lvl else 0.0
            return base_ft, offset_ft, False

    def _visualize_active_plan(self):
        active = self.uidoc.ActiveView
        if not isinstance(active, ViewPlan):
            self.txt_status.Text = "Please activate a Floor Plan or Ceiling Plan first."
            return

        self.source_plan = active
        self.txt_source_plan.Text = "Source plan: {}".format(active.Name)
        vr = active.GetViewRange()

        is_rcp = (active.ViewType == ViewType.CeilingPlan)
        plane_map = [
            ("top",    PlanViewPlane.TopClipPlane,    self.sld_top,    self.lbl_top),
            ("cut",    PlanViewPlane.CutPlane,        self.sld_cut,    self.lbl_cut),
            ("bottom", PlanViewPlane.BottomClipPlane, self.sld_bottom, self.lbl_bottom),
            ("depth",  PlanViewPlane.ViewDepthPlane,  self.sld_depth,  self.lbl_depth),
        ]

        self._suppress_slider = True
        self.server.plane_z = {}
        self.base_elevations = {}
        self.unlimited_flags = {}

        for key, p_enum, slider, label in plane_map:
            if key == "bottom" and is_rcp:
                slider.IsEnabled = False
                label.Text = "N/A (RCP)"
                continue

            slider.IsEnabled = True
            base_ft, off_ft, is_unlim = self._resolve_plane_elevation(active, vr, p_enum)
            self.base_elevations[key] = base_ft
            self.unlimited_flags[key] = is_unlim

            off_mm = round(ft_to_mm(off_ft))
            # Expand slider bounds dynamically if current offset exceeds default range
            if off_mm > slider.Maximum:
                slider.Maximum = off_mm + 2000
            if off_mm < slider.Minimum:
                slider.Minimum = off_mm - 2000

            slider.Value = off_mm
            label.Text = "Unlimited" if is_unlim else "{} mm".format(int(off_mm))
            self.server.plane_z[key] = base_ft + off_ft

        self._suppress_slider = False
        self.server.bounds = self._get_xy_bounds(active)
        self.server.is_active = True

        self._run_in_revit(lambda uiapp: uiapp.ActiveUIDocument.UpdateAllOpenViews())
        self.txt_status.Text = "Visualizing View Range for '{}'.".format(active.Name)

    def _on_slider_changed(self, key, slider, label):
        if self._suppress_slider or not self.server.is_active:
            return
        if self.unlimited_flags.get(key, False):
            return

        val_mm = round(slider.Value)
        label.Text = "{} mm".format(int(val_mm))
        self.server.plane_z[key] = self.base_elevations[key] + mm_to_ft(val_mm)
        self.txt_status.Text = "Moving the {} visualization plane...".format(key.capitalize())

        self._run_in_revit(lambda uiapp: uiapp.ActiveUIDocument.UpdateAllOpenViews())

    def _apply_view_range(self):
        if not self.source_plan:
            self.txt_status.Text = "No source plan loaded."
            return

        plan = self.source_plan
        is_rcp = (plan.ViewType == ViewType.CeilingPlan)

        # Check View Template lock
        if plan.ViewTemplateId != ElementId.InvalidElementId:
            tmpl = self.doc.GetElement(plan.ViewTemplateId)
            vr_param_id = ElementId(BuiltInParameter.PLAN_VIEW_RANGE)
            if vr_param_id not in tmpl.GetNonControlledTemplateParameterIds():
                self.txt_status.Text = "Blocked: View Range is controlled by template '{}'.".format(tmpl.Name)
                return

        offsets = {
            "top":    mm_to_ft(round(self.sld_top.Value)),
            "cut":    mm_to_ft(round(self.sld_cut.Value)),
            "bottom": mm_to_ft(round(self.sld_bottom.Value)),
            "depth":  mm_to_ft(round(self.sld_depth.Value)),
        }

        def _commit(uiapp):
            doc = uiapp.ActiveUIDocument.Document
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

        self._run_in_revit(_commit)
        self.txt_status.Text = "Applied new View Range to '{}'.".format(plan.Name)

    def _clear_visualization(self):
        self.server.is_active = False
        self._run_in_revit(lambda uiapp: uiapp.ActiveUIDocument.UpdateAllOpenViews())
        self.txt_status.Text = "Visualization cleared."

    def _on_closed(self, sender, args):
        self.server.is_active = False
        try:
            self._unregister_server()
            self.uidoc.UpdateAllOpenViews()
        except Exception:
            pass


if __name__ == "__main__":
    xaml_file = os.path.join(os.path.dirname(__file__), "ui.xaml")
    win = ViewRangeWindow(xaml_file)
    win.show()  # Modeless so you can orbit the 3D view while dragging sliders
