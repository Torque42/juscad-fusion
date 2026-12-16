"""Run the model loop and route Fusion tools over the selected session."""

import asyncio
import json
import logging
import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Literal

from openai import APIError
from pydantic import ValidationError
from starlette.websockets import WebSocketDisconnect

from .diagnostics import event, model_evidence
from .chat_images import ImagePart, MAX_IMAGES, prepare_image_inputs, text_part, user_content
from .component_link_update import valid_link_update
from .component_links import FILTERS as LINK_FILTERS, valid_link_page
from .component_suppression import valid_suppression
from .assembly_checks import CHECKS, valid_assembly_result
from .body_topology import BODY_TOPOLOGY_PAGES, valid_topology_page
from .bounding_boxes import MAX_OFFSET as MAX_BOX_OFFSET, valid_bounding_boxes
from .design_summary import valid_summary
from .files import (
    CataloguePage, ConfigurationSwitch, LinkedInsertion, OpenedDesign, Replacement,
    valid_configuration_page, valid_insert_offset,
)
from .features import TIMELINE_FEATURE_TYPES, valid_feature
from .angle import AngleResult
from .distance import DistanceResult
from .duplicate_placements import valid_duplicate_placements
from .interference import InterferenceResult, TargetInterferenceResult
from .joint_limits import LimitEdit
from .joints import JointPage
from .timeline import TimelinePage
from .motion import MAX_SAMPLES, MotionResult, RANGE_FIELDS, requested_positions
from .materials import MaterialRef, valid_material_assignment, valid_material_search
from .documents import DocumentInventory
from .inspection import returned_refs, valid_inspection
from .parameters import EditResult, ParameterPage, edit_message
from .model_stream import final_answer, stream_response
from .provider_trace import tracing_step
from .physical_properties import PhysicalPropertiesResult
from .selection import valid_selection
from .sketches import SKETCH_FILTERS, valid_sketch_entity_page, valid_sketch_page
from .store import MAX_STEERS, RunSteered
from .tool_results import fits_result_budget, model_json, valid_preview_id

log = logging.getLogger("uvicorn.error.juscad")
CATALOGUE = ("search_designs", "list_folder")
# Answered by the backend itself; never dispatched to the Fusion adapter.
LOCAL_TOOLS = ("get_fusion_expression_reference", "read_chat_turn", "ask_user", "update_plan")
RunMode = Literal["default", "plan"]
MAX_QUESTION_LENGTH = 600
MAX_OPTION_LENGTH = 180
MAX_ANSWER_LENGTH = 2000
MAX_WORK_STEPS = 12
MAX_PLAN_UPDATES = 6
MAX_PLAN_ITEMS = 8
MAX_PLAN_STEP_LENGTH = 160
PLAN_STEP_STATUSES = ("pending", "in_progress", "completed")
EDIT_NOT_STARTED = {
    "open_saved_design": "Opening the saved design did not start:",
    "insert_linked_component": "Component insertion did not start:",
    "replace_component": "Replacement did not start:",
    "switch_component_configuration": "Configuration switch did not start:",
    "update_component_link": "Component link update did not start:",
    "set_component_suppression": "Component suppression did not start:",
    "set_component_visibility": "Component visibility change did not start:",
    "set_component_isolation": "Component isolation change did not start:",
    "set_body_material": "Material assignment did not start:",
    "set_joint_limits": "Joint limits were not edited:",
    "check_motion": "Sweep did not start:",
}
TOOL_DESCRIPTIONS = {
    "update_plan": "Replace this run's visible progress checklist. Use it for substantial multi-step work. "
                   "Send the complete list with short engineer-facing steps and at most one in progress. "
                   "Update at meaningful milestones. Mark a step completed only after doing the work it describes. "
                   "Keep internal IDs out of the labels. Do not reuse a previous run's checklist.",
    "ask_user": "Pause and ask one focused question when the engineer must resolve a material ambiguity. "
                "Include up to three distinct, self-contained choices, or [] for an open question. "
                "The engineer can always type a different answer. Use the returned answer to continue the current task.",
    "search_designs": "Recursively search saved Fusion design names and folder paths. Use search terms, then refine or browse. "
                      "target_document_id selects the assembly's project (null for the Data Panel project). "
                      "project is null for that project or an exact project name/ID in its hub. Start offset at 0. "
                      "Follow next_offset. Nonzero unreadable_collections means coverage was incomplete.",
    "list_folder": "Browse immediate folders and saved designs. Use null folder_id for the project root or a returned folder ID. "
                   "Use the same target_document_id and project scope as search_designs. Start at offset 0 and follow next_offset.",
    "open_saved_design": "On explicit request, bring one saved Fusion design into view. Use the exact file_id from this turn's "
                         "saved design discovery and resolve ambiguous names or paths with the engineer. Reuses an existing "
                         "standalone tab with its in-memory edits or opens the latest saved version. Returns the active "
                         "document_id for any explicitly requested follow-up in the opened design.",
    "list_design_configurations": "Read configuration names and row IDs from the latest saved source version reported "
                                  "by Fusion. Use a file_id from discovery or occurrence inspection this turn. Start at offset 0 and "
                                  "follow next_offset. Restart at 0 if the saved version changes. The version ID "
                                  "identifies the source design containing the table.",
    "replace_component": "Replace one independent top-level external occurrence on explicit request. Use its exact current-turn "
                         "occurrence_ref and a replacement_version_id returned by saved design discovery this turn. "
                         "Resolve ambiguity with the engineer. Joints and pattern membership block replacement.",
    "insert_linked_component": "On explicit request, insert one linked top-level occurrence into an open, already saved assembly. "
                               "Use an exact source_version_id from saved design discovery in the same Fusion project this turn. "
                               "Resolve ambiguity with the engineer. Use offset_mm=null for the assembly origin or an explicit "
                               "[X, Y, Z] offset in mm in the assembly root frame. The source orientation is preserved. "
                               "Verify the insertion before reporting it. The tool does not save the assembly.",
    "switch_component_configuration": "On explicit request, switch one independent top-level occurrence to another "
                                      "configuration in its existing linked source. Inspect the occurrence for its configured "
                                      "source and read list_design_configurations this turn. Use its exact occurrence_ref and "
                                      "the chosen row's file_id, version_id and row_id as configuration_ref. If discovery "
                                      "shows a newer source version, ask the engineer to update the link in Fusion first.",
    "update_component_link": "Update a top-level external link to the latest saved version in the active assembly. "
                             "Use an exact current-turn occurrence_ref. First pass expected_update_id=null to preview "
                             "the source versions and all affected placements. Apply with the returned update_id only "
                             "on explicit request. If the request names one placement and the preview lists more, "
                             "name the affected copies and obtain confirmation before applying. The update preserves "
                             "configuration row identity, can move placements through joint solving, and leaves "
                             "saving to the engineer. Report movement and new Fusion diagnostics.",
    "set_component_suppression": "Suppress or restore one exact independent top-level occurrence in an open parametric "
                                 "design on explicit request. Use the current-turn occurrence ref to suppress, or the "
                                 "suppression ref from the open design summary to restore. A ref returned by this edit "
                                 "can be reused this turn. Resolve ambiguity with the engineer. Detected pattern, joint "
                                 "and linked projection dependencies block suppression.",
    "set_component_visibility": "On explicit request, hide or show one exact top-level component placement in the active "
                                "Fusion design. Use its current-turn occurrence_ref and the desired visible boolean. "
                                "This changes the Fusion Browser visibility control. Report effective visibility "
                                "from the result, which can differ from the control state.",
    "set_component_isolation": "On explicit request, isolate one visible component placement, or end component isolation, in the "
                               "active Fusion design. Use target with document_id and an exact current-turn entity_token "
                               "to isolate. For an explicit exit, supply only document_id. Exit uses Fusion's native visibility "
                               "restoration. A different active component isolation must be exited first.",
    "search_materials": "Find physical materials by name in Fusion's loaded material libraries. Start offset at 0 "
                        "and follow next_offset. Exact names precede partial matches. Ask when multiple materials "
                        "match the requested grade or the intended library is ambiguous.",
    "set_body_material": "Assign an exact discovered material to one solid body owned by the active Fusion design. "
                         "First pass expected_change_id=null to preview its current mass and every affected placement. "
                         "An empty placement list means a root body. If the engineer named one placement and more "
                         "would change, name the other placements and ask before applying. On explicit approval "
                         "apply with the preview's change_id. Report verified material and before/after mass "
                         "for one copy of the body, and leave saving separate.",
    "set_joint_limits": "Edit travel limits only when the engineer explicitly requests a limit change. "
                        "Read list_joints this turn. For each bound provide a number in the joint's unit, "
                        "'keep' to preserve it, or 'remove' to disable it. Preserve every unspecified bound. "
                        "A range excluding the current position is rejected. Never move a joint to make an edit fit.",
    "check_motion": "Check motion and interference for one hinge (deg) or slider (mm). Use the exact ref and "
                    "assembly_path from a fresh list_joints row. Supply start, end and a positive step with "
                    "positions=null, or an ordered positions list with start, end and step all null. A range "
                    "includes both endpoints. A list preserves repeats and reversals. Up to 101 samples. "
                    "Each sample lists placements whose root-space pose changed since the prior sample or starting "
                    "pose. no_movement flags a changed request whose sampled placement poses matched. Compare "
                    "visible-solid overlaps with the starting baseline. Report sampling, no-movement flags, "
                    "incomplete checks, omissions, unreached positions and restoration. Never infer continuous "
                    "clearance or attribute pre-existing overlaps to the joint.",
    "list_timeline": "Read the recorded modeling history or only its warnings/errors from an open design. "
                     "Start at offset 0 and follow next_offset using the same target and filter. Counts include all observed "
                     "entries before filtering or paging. Report unavailable history, unreadable groups, unknown health and "
                     "truncated diagnostics when relevant. Suppressed and rolled-back features are excluded from current computation. "
                     "An index is a zero-based Fusion timeline position. A non-null group_index is the child position in a collapsed group. "
                     "Supported feature entries may include an exact reference for inspect_feature.",
    "inspect_feature": "Read an extrusion, revolve, sweep, loft, fillet, hole, thread, thicken, draft, rib, web, chamfer, shell, mirror, "
                       "Combine, Split Body, Offset Face, Scale, parametric Pipe, or rectangular or circular pattern in an open Fusion design. Use an exact feature "
                       "reference from list_timeline or get_selection. For extrusions, reports operation, input profiles or faces, start and side extents, "
                       "and available parameter names, expressions and values in mm or degrees. For a symmetric extent, "
                       "full_length indicates whether the value is the total span or the length on each side. "
                       "To-object and through-all specify how Fusion terminates the extrusion. "
                       "For revolves, reports operation, solid or surface mode, profile or open-profile source curves, "
                       "axis and projection setting, and angular or to-object termination. A symmetric revolve angle is per side. "
                       "For sweeps, reports source profiles or body, ordered path and guide segments when available, "
                       "recorded path fractions, and applicable orientation, taper, twist, and guide settings. "
                       "For lofts, reports ordered sections, guide rails or a centerline, solid or surface mode, whether the loft "
                       "closes on itself, and applicable end conditions and edge settings. "
                       "For Combine, reports Join, Cut, or Intersect, Keep Tools, new-component status, and original body "
                       "inputs when the timeline marker is already at the feature start. "
                       "For Split Body, reports the recorded Extend Splitting Tool setting. Original bodies and splitting "
                       "geometry are available when the timeline marker is already at the feature start. "
                       "For fillets, reports edge sets, constant radius, variable radius stations, or chord length, "
                       "and available generated faces. Original fillet inputs are available only with the timeline already at the feature start. "
                       "For holes, reports diameter and tip parameters, counterbore or countersink dimensions, termination, "
                       "sketch-point count where available, and associated thread settings for tapped holes. "
                       "For threads, reports the designation, pitch, class, handedness, modeled or cosmetic status, "
                       "partial thread length, offset and reference end where applicable, and associated geometry. "
                       "Original cylindrical faces require the timeline already at the feature start. "
                       "For Thicken, reports the signed thickness and expression, symmetry, operation, tangent chaining, "
                       "corner type, and associated geometry. Symmetric thickness is per side. Original faces and surface "
                       "bodies require the timeline already at the feature start. "
                       "For Draft, reports the recorded signed angle or angles and expressions, symmetry for a single-angle "
                       "definition, pull reference, direction flip, tangent chaining, and associated geometry. Original Draft "
                       "faces require the timeline already at the feature start. "
                       "For Rib and Web, reports total thickness and its expression, symmetry, direction flip, To Next or fixed-distance "
                       "termination, recorded depth and its expression for fixed distance, and associated geometry. Web also reports "
                       "the Extend Curves setting. Original sketch curves and their parent sketches require the timeline already at the feature start. "
                       "For Offset Face, reports the signed offset and its expression. For Scale, reports the uniform factor or per-axis "
                       "factors and their expressions. For parametric Pipe, reports section shape and size, hollow status, wall thickness, "
                       "operation, and forward and reverse fractions as applicable. Original offset faces, Scale inputs and pivot, and the "
                       "ordered Pipe path require the timeline already at the feature start. "
                       "For chamfers, reports per-set distances or distance and angle, tangent chain and flip settings, "
                       "corner treatment, and surviving generated faces. Original chamfer inputs require the timeline already at the feature start. "
                       "For shells, reports recorded inside and outside thickness settings, corner type, tangent chaining, and surviving "
                       "generated faces. Original shell face and body inputs require the timeline already at the feature start. "
                       "For mirrors, reports the plane, available original inputs, and the requested Combine setting. "
                       "Combine can leave separate bodies when Fusion cannot join them. Report Fusion's diagnostic if present. "
                       "For rectangular patterns, reports per-direction quantity, signed distance, symmetry and spacing versus span. "
                       "For circular patterns, reports quantity, axis, signed total angle, and symmetry. A position count includes the original "
                       "position and suppressed positions when Fusion retains them. Each position can contain multiple items. "
                       "A nonparametric feature can lack the original definition. This is a read-only inspection.",
    "list_sketches": "Read Fusion's recorded sketch constraint and health status in an open design. "
                     "Lists sketch names and owning component definitions exposed at the current timeline position, excluding linked designs. "
                     "Use 'underconstrained' to list only sketches with that recorded status, or 'all' for complete detail. "
                     "Empty, compute-deferred, inactive and unverified sketches are counted separately. "
                     "Direct modeling provides constraint status but has no timeline health diagnostics. "
                     "Report incomplete coverage, including omitted unreadable records and a rolled-back or unreadable timeline marker. "
                     "Null names or warning/error messages mean that metadata was unavailable. "
                     "The inventory leaves the timeline and sketches as they are. "
                     "Start at offset 0 and follow next_offset with the same filter and target. Restart if the design changes.",
    "list_sketch_entities": "Inspect recorded constraint status for curves and points in one open sketch. "
                            "Use its exact sketch reference from list_sketches or get_selection. "
                            "Use 'underconstrained' for that status only or 'all' to include every observed status. "
                            "Rows identify geometry in sketch-local millimeters and exclude the implicit origin. "
                            "Curves and their points can have different statuses. These are native flags, "
                            "with unverified status for a deferred or otherwise unverified sketch. "
                            "Set include_relationships=true to read attached constraints and dimensions on each returned entity "
                            "and on a curve's start, end and center points where available. "
                            "Text boundaries may appear as construction curves. Start at offset 0 and follow next_offset "
                            "with the same sketch, filter and option. Restart if the sketch changes.",
    "list_component_links": "Report externally linked occurrences in an open design, including nested placements. "
                            "Use filter=null (or 'attention') to show newer source versions, unverified source versions, "
                            "or links Fusion flags as out of date. Use 'all' for the full inventory. Compare linked and latest "
                            "saved source versions separately from Fusion's nullable flag for the occurrence. A newer configured "
                            "source does not prove that a specific configuration changed. Report unreadable occurrences and "
                            "unverified comparisons. Start offset at 0 and follow next_offset. Pages are live; restart at "
                            "offset 0 if the assembly structure changed. This tool does not edit anything.",
    "list_joints": "List standard and as-built joints across the target assembly, including nested placements. "
                   "Read endpoint paths, joint type, lock and suppression, and hinge/slider positions and limits. "
                   "Origins are XYZ in mm in the root assembly at the current pose, labelled by endpoint for "
                   "standard joints and as_built for the single as-built origin. Motion axes have named rotation "
                   "or translation directions as unit XYZ vectors in the same frame. Nominal DOF describes the joint "
                   "type in isolation and is independent of lock, suppression, and other assembly constraints. "
                   "An absent motion bound is disabled. A null field is unavailable. A motion.value_unavailable_reason "
                   "explains why Fusion cannot attribute a position to an as-built joint placement. This inventory excludes rigid "
                   "groups and assembly constraints. Start at offset 0 and follow next_offset.",
    "check_target_interference": "Check one body or occurrence against the visible remainder, or multiple explicit targets "
                                 "against each other. Use exact current-turn references. Explicit occurrences include hidden "
                                 "solids and descendants. Returns body placements and available positive overlap volumes in mm³.",
    "check_assembly": "Check an open design. Pass checks=null for all six checks, or a nonempty list of only those requested. "
                      "Interference checks visible solids. Duplicate placements include hidden and nested parts, matching part, "
                      "configuration and assembly pose. Joint health reports Fusion warnings, errors and missing or uncertain "
                      "endpoints for active standard and as-built joints. Suppressed joints are informational. Unanchored groups "
                      "reports connected sets without a verified grounding chain and withholds findings affected by unreadable or "
                      "unsupported relationships. Anchored components may still move on their joints. Constraint health reports "
                      "Fusion warnings and errors from assembly constraints and constraint sets, with available messages and "
                      "placement paths. It counts inactive and unreadable entries separately. Each check reports "
                      "its own coverage, findings and omissions.",
    "read_chat_turn": "Read a page of a previous turn in this chat, including tool evidence and outcome. "
                      "Turn numbers start at 1. Set image_number to null for text, start offset at 0, and follow next_offset. "
                      "To see an earlier image, set its 1-based image_number and use offset 0.",
    "set_parameter": "Edit one numeric Fusion parameter. First read list_parameters on this turn. "
                     "Use its exact design ID, parameter name and current expression as expected_expression. "
                     "Supply the requested right-hand-side Fusion expression. A warning pauses for the engineer.",
    "save_design": "Only on an explicit save request, save all pending changes to one open Fusion design in its existing file. "
                   "Use the intended target_document_id. Already saved means no pending changes. "
                   "A saved result confirms the Fusion desktop save. Cloud completion is unverified.",
    "get_fusion_expression_reference": "Look up numeric Fusion Design parameter expression syntax and unit rules, "
                                       "including functions and conditionals. Takes no arguments.",
    "list_parameters": "Read numeric user and model parameters of one open design, including expressions, "
                       "values with units, and owning features when available. depends_on lists upstream parameter names "
                       "and can include indirect dependencies. Use the expression to identify direct references. "
                       "Start at offset 0. Pass next_offset to read more if needed. Null next_offset ends the list.",
    "measure_distance": "Measure Fusion minimum distance between two exact entity refs from the same open design. "
                        "Returns the design length unit and available closest points in design-root coordinates.",
    "measure_angle": "Read Fusion's native angle in degrees between two exact current-turn references in the same "
                     "open design. Both inputs must be planar B-Rep faces or straight B-Rep edges. Mixed pairs are "
                     "supported. The result may be obtuse. The angular measurement alone does not establish contact.",
    "get_bounding_boxes": "Read axis-aligned XYZ bounds in mm in the root coordinates of an open Fusion design. "
                          "Use refs=null to page through visible solid and surface B-Rep bodies. Otherwise give exact "
                          "current-turn body or occurrence refs in order, including hidden entities if requested. "
                          "An occurrence covers its B-Rep bodies and descendants. Start offset at 0 and follow "
                          "next_offset with the same refs. Bounds enclose geometry and cannot prove contact.",
    "list_body_faces": "List the faces of one B-Rep body in an open Fusion design. Use its exact current-turn "
                       "body_ref, including the intended placement. Returns surface types, areas in mm² and "
                       "centroids in root-assembly mm. Null means a field or exact face reference is unavailable. "
                       "Start offset at 0 and follow next_offset with the same body. Use returned face refs for "
                       "inspection, distance measurement or highlighting.",
    "list_body_edges": "List the edges of one B-Rep body in an open Fusion design. Use its exact current-turn "
                       "body_ref, including the intended placement. Returns curve types, lengths, endpoints, "
                       "and circle or arc centers and radii where available. Units are mm in the design-root "
                       "frame. Endpoints may coincide on a closed edge. Start offset at 0 and follow next_offset "
                       "with the same body. Use returned edge refs for inspection, distance measurement or highlighting.",
    "list_body_vertices": "List the vertices of one B-Rep body in an open Fusion design. Use its exact "
                          "current-turn body_ref, including the intended placement. Returns vertex refs and "
                          "XYZ positions in design-root mm. Null means the field is unavailable. Start offset "
                          "at 0 and follow next_offset with the same body. Use returned vertex refs for "
                          "inspection, distance measurement or highlighting.",
    "list_body_holes": "List verified simple holes in one solid B-Rep body in an open Fusion design, including imported STEP. "
                       "Use its exact current-turn body_ref for the intended placement. Covers straight constant-diameter "
                       "through-holes and flat-bottom blind holes. Returns diameter, axial depth and opening centers in "
                       "design-root mm, a unit axis from the first opening toward the other opening or floor, and an "
                       "exact cylindrical wall ref where available. Start offset at 0 and follow next_offset with the same "
                       "body. Explain limited coverage when unclassified_walls or unreadable_faces are reported.",
    "get_physical_properties": "Measure mass, volume and center of mass of a whole open design (target with document_id) "
                               "or one occurrence and its descendants (target with an exact current-turn occurrence "
                               "ref). Includes every placement, including hidden ones. Returns kg, mm³ and design-root "
                               "[x, y, z] in mm. Center of mass is null for zero mass.",
    "inspect_entity": "Inspect one entity using an exact current-turn ref from a Fusion tool. "
                      "Accepts document_id or file_id refs as returned. Saved-file reads use the live design "
                      "if open, including unsaved edits, or the latest saved design in the background. Returns geometry, "
                      "measurements with units, physical properties, and related entities.",
    "select_entities": "Show or highlight exact current-turn refs in the target design. An inactive target pauses for "
                       "the engineer to approve switching designs. Use append=false to "
                       "replace the selection in the requested order ([] clears). Use append=true to retain the current "
                       "selection and add missing entities in order ([] makes no change). On failure report the observed state.",
    "get_selection": "Read the current ordinary canvas/browser selection in the active Fusion design. Returns "
                     "document, exact total, ordered objects and omitted count. Command dialog inputs are separate.",
    "get_design_summary": "Read one design's name, length unit, component groups, occurrence placements and B-Rep bodies and reversible JusCAD suppressions. "
                          "Set exactly one of target_document_id (open design) and file_id (lineage ID from saved design "
                          "discovery this turn), with null for the other. A file lookup uses live unsaved edits if open or "
                          "the latest saved design in the background. Omission counts report bounded detail.",
    "get_active_document_name": "Read the currently active Fusion design name, or null if no design is active.",
    "list_open_documents": "List open, visible Fusion designs with IDs, names and the active design ID. Names can repeat. "
                           "is_saved means the design has been saved at least once. is_modified means Fusion reports pending "
                           "changes. is_read_only describes the saved file. Null or absent flags mean unavailable or inapplicable.",
}
REF_PROPERTIES = {"document_id": {"type": "string"}, "entity_token": {"type": "string"}}
REF_SCHEMA = {"type": "object", "properties": REF_PROPERTIES,
              "required": list(REF_PROPERTIES), "additionalProperties": False}
SUPPRESSION_REF_SCHEMA = {
    "type": "object", "properties": {"document_id": REF_PROPERTIES["document_id"], "suppression_id": {"type": "string"}},
    "required": ["document_id", "suppression_id"], "additionalProperties": False,
}
DOCUMENT_TARGET_SCHEMA = {"type": "object", "properties": {"document_id": REF_PROPERTIES["document_id"]},
                          "required": ["document_id"], "additionalProperties": False}
FILE_REF_PROPERTIES = {"file_id": {"type": "string"}, "entity_token": {"type": "string"}}
FILE_REF_SCHEMA = {"type": "object", "properties": FILE_REF_PROPERTIES,
                   "required": list(FILE_REF_PROPERTIES), "additionalProperties": False}
REF_KEYS = {"inspect_entity": ("ref",), "measure_distance": ("first", "second"), "measure_angle": ("first", "second"),
            "inspect_feature": ("feature_ref",),
            "switch_component_configuration": ("occurrence_ref",),
            "update_component_link": ("occurrence_ref",),
            "set_component_visibility": ("occurrence_ref",),
            "set_body_material": ("body_ref",),
            "list_sketch_entities": ("sketch_ref",),
            **dict.fromkeys(BODY_TOPOLOGY_PAGES, ("body_ref",))}
CONFIGURATION_REF_PROPERTIES = {key: {"type": "string", "minLength": 1} for key in ("file_id", "version_id", "row_id")}
CONFIGURATION_REF_SCHEMA = {"type": "object", "properties": CONFIGURATION_REF_PROPERTIES,
                            "required": list(CONFIGURATION_REF_PROPERTIES), "additionalProperties": False}
MATERIAL_REF_PROPERTIES = {key: {"type": "string", "minLength": 1} for key in ("library_id", "material_id")}
MATERIAL_REF_SCHEMA = {"type": "object", "properties": MATERIAL_REF_PROPERTIES,
                       "required": list(MATERIAL_REF_PROPERTIES), "additionalProperties": False}
LIMIT_ACTION = {"anyOf": [{"type": "number"}, {"type": "string", "enum": ["keep", "remove"]}]}
CATALOGUE_SCOPE = {"target_document_id": {"type": ["string", "null"]},
                   "project": {"type": ["string", "null"]}, "offset": {"type": "integer", "minimum": 0}}
PARAMETERS = {
    "update_plan": {"plan": {"type": "array", "minItems": 2, "maxItems": MAX_PLAN_ITEMS, "items": {
        "type": "object", "properties": {
            "step": {"type": "string", "minLength": 1, "maxLength": MAX_PLAN_STEP_LENGTH},
            "status": {"type": "string", "enum": list(PLAN_STEP_STATUSES)},
        }, "required": ["step", "status"], "additionalProperties": False,
    }}},
    "search_designs": {**CATALOGUE_SCOPE, "query": {"type": "string", "minLength": 1}},
    "list_folder": {**CATALOGUE_SCOPE, "folder_id": {"type": ["string", "null"]}},
    "open_saved_design": {"file_id": {"type": "string", "minLength": 1}},
    "list_design_configurations": {"file_id": {"type": "string", "minLength": 1},
                                   "offset": {"type": "integer", "minimum": 0, "maximum": MAX_BOX_OFFSET}},
    "replace_component": {"occurrence_ref": REF_SCHEMA, "replacement_version_id": {"type": "string"}},
    "insert_linked_component": {"target_document_id": {"type": "string"}, "source_version_id": {"type": "string"},
                                "offset_mm": {"type": ["array", "null"], "minItems": 3, "maxItems": 3,
                                              "items": {"type": "number"}}},
    "set_component_suppression": {"ref": {"anyOf": [REF_SCHEMA, SUPPRESSION_REF_SCHEMA]}, "suppressed": {"type": "boolean"}},
    "set_joint_limits": {"ref": REF_SCHEMA, "assembly_path": {"type": ["string", "null"]},
                         "unit": {"type": "string", "enum": ["deg", "mm"]},
                         "minimum": LIMIT_ACTION, "maximum": LIMIT_ACTION},
    "check_motion": {"ref": REF_SCHEMA, "assembly_path": {"type": ["string", "null"]},
                     "unit": {"type": "string", "enum": ["deg", "mm"]},
                     **{key: {"type": ["number", "null"]} for key in RANGE_FIELDS},
                     "positions": {"type": ["array", "null"], "items": {"type": "number"},
                                   "minItems": 1, "maxItems": MAX_SAMPLES}},
    "select_entities": {"target_document_id": {"type": "string"}, "refs": {"type": "array", "items": REF_SCHEMA},
                        "append": {"type": "boolean"}},
    "check_target_interference": {"target_document_id": {"type": "string"},
                                  "targets": {"type": "array", "minItems": 1, "items": REF_SCHEMA}},
    "check_assembly": {"target_document_id": {"type": "string"},
                       "checks": {"anyOf": [{"type": "null"}, {"type": "array", "minItems": 1,
                                                              "items": {"type": "string", "enum": list(CHECKS)}}]}},
    "read_chat_turn": {"turn": {"type": "integer", "minimum": 1}, "offset": {"type": "integer", "minimum": 0},
                       "image_number": {"type": ["integer", "null"], "minimum": 1, "maximum": MAX_IMAGES}},
    "ask_user": {"question": {"type": "string", "minLength": 1, "maxLength": MAX_QUESTION_LENGTH},
                 "options": {"type": "array", "maxItems": 3,
                             "items": {"type": "string", "minLength": 1, "maxLength": MAX_OPTION_LENGTH}}},
    "set_parameter": {key: {"type": "string", "minLength": 1}
                      for key in ("target_document_id", "name", "expected_expression", "expression")},
    "save_design": {"target_document_id": {"type": "string", "minLength": 1}},
    "list_timeline": {"target_document_id": {"type": "string"}, "filter": {"type": "string", "enum": ["all", "issues"]},
                      "offset": {"type": "integer", "minimum": 0}},
    "list_sketches": {"target_document_id": {"type": "string"}, "filter": {"type": "string", "enum": list(SKETCH_FILTERS)},
                      "offset": {"type": "integer", "minimum": 0, "maximum": MAX_BOX_OFFSET}},
    "list_component_links": {"target_document_id": {"type": "string"},
                             "filter": {"type": ["string", "null"], "enum": [*LINK_FILTERS, None]},
                             "offset": {"type": "integer", "minimum": 0, "maximum": MAX_BOX_OFFSET}},
    "search_materials": {"query": {"type": "string", "minLength": 1, "maxLength": 200},
                         "offset": {"type": "integer", "minimum": 0, "maximum": MAX_BOX_OFFSET}},
    "list_joints": {"target_document_id": {"type": "string"}, "offset": {"type": "integer", "minimum": 0}},
    "list_parameters": {"target_document_id": {"type": "string"}, "offset": {"type": "integer", "minimum": 0}},
    "get_design_summary": {key: {"type": ["string", "null"]} for key in ("target_document_id", "file_id")},
    "get_physical_properties": {"target": {"anyOf": [DOCUMENT_TARGET_SCHEMA, REF_SCHEMA]}},
    "set_component_isolation": {"target": {"anyOf": [DOCUMENT_TARGET_SCHEMA, REF_SCHEMA]}},
    "get_bounding_boxes": {"target_document_id": {"type": "string"},
                           "refs": {"type": ["array", "null"], "minItems": 1, "items": REF_SCHEMA},
                           "offset": {"type": "integer", "minimum": 0, "maximum": MAX_BOX_OFFSET}},
    **{tool: {key: REF_SCHEMA for key in keys} for tool, keys in REF_KEYS.items()},
    "list_sketch_entities": {"sketch_ref": REF_SCHEMA, "filter": {"type": "string", "enum": list(SKETCH_FILTERS)},
                             "offset": {"type": "integer", "minimum": 0, "maximum": MAX_BOX_OFFSET},
                             "include_relationships": {"type": "boolean"}},
    "switch_component_configuration": {"occurrence_ref": REF_SCHEMA, "configuration_ref": CONFIGURATION_REF_SCHEMA},
    "update_component_link": {"occurrence_ref": REF_SCHEMA,
                              "expected_update_id": {"type": ["string", "null"], "pattern": "^[0-9a-f]{64}$"}},
    "set_component_visibility": {"occurrence_ref": REF_SCHEMA, "visible": {"type": "boolean"}},
    "set_body_material": {"body_ref": REF_SCHEMA, "material_ref": MATERIAL_REF_SCHEMA,
                          "expected_change_id": {"type": ["string", "null"], "pattern": "^[0-9a-f]{64}$"}},
    **{tool: {"body_ref": REF_SCHEMA, "offset": {"type": "integer", "minimum": 0, "maximum": MAX_BOX_OFFSET}}
       for tool in BODY_TOPOLOGY_PAGES},
    "inspect_entity": {"ref": {"anyOf": [REF_SCHEMA, FILE_REF_SCHEMA]}},
}
TOOLS = [
    {"type": "function", "name": name, "description": description, "strict": True,
     "parameters": {"type": "object", "properties": PARAMETERS.get(name, {}),
                    "required": list(PARAMETERS.get(name, {})), "additionalProperties": False}}
    for name, description in TOOL_DESCRIPTIONS.items()
]
WORK_TOOLS = [tool for tool in TOOLS if tool["name"] != "update_plan"]
PROGRESS_TOOLS = [tool for tool in TOOLS if tool["name"] == "update_plan"]
PLAN_READ_TOOLS = {
    "search_designs", "list_folder", "list_design_configurations", "search_materials",
    "list_open_documents", "get_active_document_name", "get_design_summary", "get_selection",
    "list_component_links", "list_joints", "list_parameters", "list_timeline", "list_sketches", "list_sketch_entities",
    "inspect_entity", "inspect_feature", "measure_distance", "measure_angle", "get_bounding_boxes",
    "list_body_faces", "list_body_edges", "list_body_vertices", "list_body_holes", "get_physical_properties",
    "check_target_interference", "check_assembly", "get_fusion_expression_reference", "read_chat_turn", "ask_user",
}
PLAN_PREVIEWS = {
    "update_component_link": ("expected_update_id", "Preview the latest link version and affected placements without applying the update."),
    "set_body_material": ("expected_change_id", "Preview a material assignment and its affected placements without assigning the material."),
}


def plan_tool_spec(tool):
    key, description = PLAN_PREVIEWS[tool["name"]]
    params = tool["parameters"]
    return {**tool, "description": description + " Set " + key + " to null.", "parameters": {
        **params, "properties": {**params["properties"], key: {"type": "null"}},
    }}


PLAN_TOOLS = [plan_tool_spec(tool) if tool["name"] in PLAN_PREVIEWS else tool for tool in TOOLS
              if tool["name"] in PLAN_READ_TOOLS or tool["name"] in PLAN_PREVIEWS]
BACKEND_DIR = Path(__file__).resolve().parent
INSTRUCTIONS = (BACKEND_DIR / "prompts" / "system.md").read_text(encoding="utf-8")
PLAN_INSTRUCTIONS = INSTRUCTIONS + "\n\n" + (BACKEND_DIR / "prompts" / "plan.md").read_text(encoding="utf-8")
EXPRESSION_REFERENCE = (BACKEND_DIR / "references" / "fusion_design_expressions.md").read_text(encoding="utf-8")


def valid_result(tool, result, target=None, args=None, *, file_id=None):
    if tool == "open_saved_design":
        try:
            opened = OpenedDesign.model_validate(result)
            return (fits_result_budget(result) and opened.file_id == args["file_id"]
                    and bool(opened.document_id.strip()) and bool(opened.document_name.strip()))
        except (ValueError, TypeError, KeyError, RecursionError):
            return False
    if tool == "list_design_configurations":
        return valid_configuration_page(result, args)
    if tool == "switch_component_configuration":
        try:
            return fits_result_budget(result) and ConfigurationSwitch.model_validate(result).matches(args["configuration_ref"])
        except (ValueError, KeyError, TypeError, RecursionError):
            return False
    if tool == "get_bounding_boxes":
        return valid_bounding_boxes(result, target, args)
    if tool in BODY_TOPOLOGY_PAGES:
        return valid_topology_page(tool, result, target, args)
    if tool == "save_design":
        if (not isinstance(result, dict) or result.get("document_id") != target
                or target is None or not isinstance(result.get("document_name"), str)):
            return False
        fields = {"status", "document_id", "document_name"}
        status = result.get("status")
        if status == "saved":
            return set(result) == fields | {"cloud_completion"} and result["cloud_completion"] == "unverified"
        if status == "fusion_command_active":
            return set(result) == fields | {"command_id"} and isinstance(result["command_id"], str)
        return set(result) == fields and status in (
            "already_saved", "first_save_required", "read_only", "refused", "inspection_required")
    if tool == "list_timeline":
        try:
            page = TimelinePage.model_validate(result)
            return (fits_result_budget(result) and page.matches(args["filter"], args["offset"])
                    and all(entry.ref is None or entry.ref.document_id == target for entry in page.entries))
        except (ValueError, TypeError, KeyError):
            return False
    if tool == "inspect_feature":
        return valid_feature(result, target)
    if tool == "list_component_links":
        return valid_link_page(result, args)
    if tool == "list_sketches":
        return valid_sketch_page(result, target, args)
    if tool == "list_sketch_entities":
        return valid_sketch_entity_page(result, target, args)
    if tool == "search_materials":
        return valid_material_search(result, args)
    if tool == "set_body_material":
        return valid_material_assignment(result, args)
    if tool == "update_component_link":
        return valid_link_update(result, args["expected_update_id"])
    if tool in (*CATALOGUE, "replace_component", "insert_linked_component"):
        try:
            if not fits_result_budget(result):
                return False
            if tool == "replace_component":
                return Replacement.model_validate(result).version_id == args["replacement_version_id"]
            if tool == "insert_linked_component":
                return LinkedInsertion.model_validate(result).matches(args)
            page = CataloguePage.model_validate(result)
            return ((page.next_offset is None or (bool(page.entries) and page.next_offset == args["offset"] + len(page.entries)))
                    and (tool == "list_folder" or all(row.kind == "design" for row in page.entries)))
        except (ValueError, KeyError, TypeError):
            return False
    if tool == "set_component_suppression":
        return valid_suppression(result, target, args)
    if tool == "set_component_visibility":
        return (isinstance(result, dict) and set(result) == {"status", "occurrence_path", "light_bulb_on", "visible"}
                and result["status"] in ("changed", "already_set")
                and isinstance(result["occurrence_path"], str) and bool(result["occurrence_path"].strip())
                and type(result["visible"]) is bool and result["light_bulb_on"] is args["visible"]
                and (not result["visible"] or result["light_bulb_on"])
                and fits_result_budget(result))
    if tool == "set_component_isolation":
        if not isinstance(result, dict) or set(result) != {"status", "occurrence_path"}:
            return False
        entering = "entity_token" in args["target"]
        status, path = result["status"], result["occurrence_path"]
        if not entering and status == "not_isolated":
            return path is None
        return (status in (("isolated", "already_isolated") if entering else ("exited",))
                and isinstance(path, str) and bool(path.strip()) and fits_result_budget(result))
    if tool == "set_joint_limits":
        try:
            return LimitEdit.model_validate(result).matches(args)
        except (ValueError, TypeError, KeyError):
            return False
    if tool == "check_motion":
        try:
            if not fits_result_budget(result):
                return False
            sweep = MotionResult.model_validate(result)
            return args is None or sweep.matches_request(args)
        except (ValueError, TypeError, RecursionError):
            return False
    if tool == "check_interference":
        try:
            InterferenceResult.model_validate(result)
            return True
        except ValidationError:
            return False
    if tool == "check_duplicate_placements":
        return valid_duplicate_placements(result, target)
    if tool == "check_target_interference":
        try:
            return TargetInterferenceResult.model_validate(result).matches(target, args)
        except (ValueError, TypeError, KeyError, RecursionError):
            return False
    if tool == "check_assembly":
        return valid_assembly_result(result, target, args)
    if tool == "set_parameter":
        try:
            EditResult.model_validate(result)
            return True
        except ValidationError:
            return False
    if tool == "inspect_entity":
        return valid_inspection(result, target, file_id)
    if tool == "select_entities":
        if not isinstance(result, dict) or not fits_result_budget(result) or result.get("document_id") != target:
            return False
        snapshot = result.copy()
        status = snapshot.pop("status", None)
        if not valid_selection(snapshot):
            return False
        if status in ("restored", "partially_restored"):
            return True
        if status != "applied" or args is None:
            return False
        requested = len(args["refs"])
        return snapshot["total"] >= requested if args.get("append", False) else snapshot["total"] == requested
    if tool == "get_selection":
        return valid_selection(result)
    if tool == "get_design_summary":
        return valid_summary(result, target, file_id)
    if tool == "get_physical_properties":
        try:
            if not fits_result_budget(result):
                return False
            parsed = PhysicalPropertiesResult.model_validate(result)
            return ((parsed.center_of_mass is None) == (parsed.mass == 0)
                    and (args is None or (parsed.occurrence_path is None) == ("entity_token" not in args["target"])))
        except (ValueError, TypeError, KeyError, RecursionError):
            return False
    if tool in ("measure_distance", "measure_angle", "list_parameters", "list_joints"):
        try:
            schema = {"measure_distance": DistanceResult, "measure_angle": AngleResult,
                      "list_parameters": ParameterPage, "list_joints": JointPage}[tool]
            parsed = schema.model_validate(result)
            return tool != "list_joints" or all(not j.ref or j.ref.document_id == target for j in parsed.joints)
        except ValidationError:
            return False
    if tool == "list_open_documents":
        try:
            DocumentInventory.model_validate(result, by_alias=True, by_name=False, extra="forbid")
            return True
        except ValidationError:
            return False
    return (tool == "get_active_document_name" and isinstance(result, dict) and set(result) == {"name"}
            and (result["name"] is None or isinstance(result["name"], str)))


class RunError(Exception):
    pass


class ToolError(Exception):
    """A definitive outcome the model can use to recover or explain."""

    def __init__(self, reason, execution, result=None):
        super().__init__(reason)
        self.output = {"error": reason, "execution": execution}
        if result is not None:
            self.output["result"] = result


def valid_clarification_text(value, limit):
    return (isinstance(value, str) and 0 < len(value) <= limit and bool(value.strip())
            and re.search(r"[\x00\ud800-\udfff]", value) is None)


def validate_call(name, args, documents, refs, parameters, joints=None, versions=None, files=None, file_refs=None,
                  suppression_refs=None, *, configuration_rows=None, catalogue_files=None, materials=None):
    def reject(reason):
        raise ToolError(reason, "rejected_before_execution")

    if name not in TOOL_DESCRIPTIONS:
        reject(f"Unknown tool {name}. Use one of the provided tool definitions.")
    keys = PARAMETERS.get(name, {})
    if name == "get_design_summary":
        if not isinstance(args, dict) or set(args) - set(keys):
            reject("Supply either target_document_id or file_id.")
        target, file_id = args.get("target_document_id"), args.get("file_id")
        if (target is None) == (file_id is None):
            reject("Supply either target_document_id or file_id.")
        if file_id is not None:
            if not isinstance(file_id, str) or file_id not in (files or ()):
                reject("Use a saved design's file_id from discovery this turn.")
            return file_id
        if not isinstance(target, str) or target not in documents:
            reject("Unknown target document. Use list_open_documents for current IDs.")
        return target
    argument_shapes = (set(keys),)
    if name == "check_motion":
        # The provider sends nulls for unused fields. Legacy range calls omit positions.
        argument_shapes += (set(keys) - {"positions"}, set(keys) - set(RANGE_FIELDS))
    if name == "select_entities":
        argument_shapes += (set(keys) - {"append"},)
    if name == "list_sketch_entities":
        argument_shapes += (set(keys) - {"include_relationships"},)
    if name == "read_chat_turn":
        argument_shapes += (set(keys) - {"image_number"},)
    if not isinstance(args, dict) or set(args) not in argument_shapes:
        reject(f"{name} requires exactly these arguments: {', '.join(keys) or '(none)'}.")
    if name == "update_plan":
        plan = args["plan"]
        if (not isinstance(plan, list) or not 2 <= len(plan) <= MAX_PLAN_ITEMS
                or not all(isinstance(item, dict) and set(item) == {"step", "status"}
                           and valid_clarification_text(item["step"], MAX_PLAN_STEP_LENGTH)
                           and item["step"].splitlines() == [item["step"]]
                           and item["status"] in PLAN_STEP_STATUSES for item in plan)):
            reject(f"Provide 2 to {MAX_PLAN_ITEMS} single-line steps of at most {MAX_PLAN_STEP_LENGTH} characters "
                   f"with a status of {', '.join(PLAN_STEP_STATUSES)}.")
        if sum(item["status"] == "in_progress" for item in plan) > 1:
            reject("At most one step can be in progress.")
        return None
    if name == "ask_user":
        choices = args["options"]
        if not valid_clarification_text(args["question"], MAX_QUESTION_LENGTH):
            reject("Ask one focused question using at most 600 characters.")
        if (not isinstance(choices, list) or len(choices) > 3
                or not all(valid_clarification_text(choice, MAX_OPTION_LENGTH) for choice in choices)
                or len({choice.strip().casefold() for choice in choices}) != len(choices)):
            reject("Offer up to three distinct choices using at most 180 characters each, or use an empty list.")
        return None
    if name in ("list_design_configurations", "open_saved_design"):
        file_id = args["file_id"]
        allowed_files = catalogue_files if name == "open_saved_design" else files
        if not isinstance(file_id, str) or file_id not in (allowed_files or ()):
            reject("Use a saved design's file_id from discovery this turn.")
        if name == "list_design_configurations" and (type(args["offset"]) is not int or not 0 <= args["offset"] <= MAX_BOX_OFFSET):
            reject("Use a nonnegative page offset within the supported range.")
        return file_id
    if name in ("get_physical_properties", "set_component_isolation"):
        ref = args["target"]
        if (not isinstance(ref, dict) or set(ref) not in ({"document_id"}, set(REF_PROPERTIES))
                or not all(isinstance(value, str) and value.strip() for value in ref.values())):
            reject("Use a target with document_id and, for one occurrence, its entity_token.")
        target = ref["document_id"]
        if target not in documents:
            reject("Unknown target document. Use list_open_documents for current IDs.")
        if "entity_token" in ref and (target, ref["entity_token"]) not in refs:
            reject("Use an exact occurrence reference returned by a Fusion tool this turn.")
        return target
    if name == "set_component_suppression":
        ref = args["ref"]
        if type(args["suppressed"]) is not bool:
            reject("Specify suppressed as true or false.")
        if (not isinstance(ref, dict) or set(ref) not in (set(REF_PROPERTIES), {"document_id", "suppression_id"})
                or not all(isinstance(v, str) and v.strip() for v in ref.values())
                or ref["document_id"] not in documents):
            reject("Use an exact reference in an open design.")
        key = (ref["document_id"], ref.get("suppression_id", ref.get("entity_token")))
        if key not in ((suppression_refs or ()) if "suppression_id" in ref else refs):
            reject("Read the exact occurrence or suppression reference from Fusion this turn.")
        return ref["document_id"]
    if name == "read_chat_turn":
        if any(type(args[k]) is not int or not minimum <= args[k] <= 2**63-1
               for k, minimum in (("turn", 1), ("offset", 0))):
            reject("Use a positive turn number and a nonnegative character offset.")
        image_number = args.get("image_number")
        if image_number is not None and (type(image_number) is not int
                                         or not 1 <= image_number <= MAX_IMAGES or args["offset"] != 0):
            reject("Use a valid image number and offset 0 to view an image.")
    target = args.get("target_document_id")
    if "target_document_id" in keys and not (name in CATALOGUE and target is None) and (not isinstance(target, str) or target not in documents):
        reject("Unknown target document. Use list_open_documents for current IDs.")
    if name == "list_timeline" and args["filter"] not in ("all", "issues"):
        reject("Use timeline filter all or issues.")
    if name in ("list_sketches", "list_sketch_entities"):
        if args["filter"] not in SKETCH_FILTERS:
            reject("Use sketch filter all or underconstrained.")
        if type(args["offset"]) is not int or not 0 <= args["offset"] <= MAX_BOX_OFFSET:
            reject("Use a nonnegative page offset within the supported range.")
        if type(args.get("include_relationships", False)) is not bool:
            reject("include_relationships must be true or false.")
    if name == "list_component_links":
        if args["filter"] not in (*LINK_FILTERS, None):
            reject("Use link filter attention or all, or null for attention.")
        if type(args["offset"]) is not int or not 0 <= args["offset"] <= MAX_BOX_OFFSET:
            reject("Use a nonnegative page offset within the supported range.")
    if name == "search_materials":
        if not isinstance(args["query"], str) or not args["query"].strip() or len(args["query"]) > 200:
            reject("Use a material name or grade up to 200 characters.")
        if type(args["offset"]) is not int or not 0 <= args["offset"] <= MAX_BOX_OFFSET:
            reject("Use a nonnegative page offset within the supported range.")
    if name in (*CATALOGUE, "list_parameters", "list_joints", "list_timeline") and (type(args["offset"]) is not int or args["offset"] < 0):
        reject("Page offset must be a nonnegative integer.")
    if name in BODY_TOPOLOGY_PAGES and (type(args["offset"]) is not int or not 0 <= args["offset"] <= MAX_BOX_OFFSET):
        reject("Use a nonnegative page offset within the supported range.")
    if name in CATALOGUE:
        for key in ("project", "folder_id", "query"):
            if key in args and not (args[key] is None and key != "query") and not (
                    isinstance(args[key], str) and args[key].strip()):
                reject(f"Invalid {key}.")
    if name == "replace_component":
        version = args["replacement_version_id"]
        if not isinstance(version, str) or version not in (versions or ()):
            reject("Use an exact replacement version ID from saved design discovery this turn.")
    if name == "insert_linked_component":
        version = args["source_version_id"]
        if not isinstance(version, str) or version not in (versions or ()):
            reject("Use an exact source version ID from saved design discovery this turn.")
        if not valid_insert_offset(args["offset_mm"]):
            reject("Use null for the assembly origin or three finite XYZ offsets in mm.")
    if name == "switch_component_configuration":
        configuration = args["configuration_ref"]
        if (not isinstance(configuration, dict) or set(configuration) != set(CONFIGURATION_REF_PROPERTIES)
                or not all(isinstance(value, str) and value.strip() for value in configuration.values())):
            reject("Use the configuration row's exact file ID, source version ID and row ID.")
        seen = (configuration_rows or {}).get(configuration["file_id"])
        if seen is None or seen[0] != configuration["version_id"] or configuration["row_id"] not in seen[1]:
            reject("Use an exact row returned by configuration discovery this turn.")
    if name == "update_component_link" and not valid_preview_id(args["expected_update_id"]):
        reject("Use null to preview or use the exact update ID returned by the preview.")
    if name == "set_component_visibility" and type(args["visible"]) is not bool:
        reject("Specify visible as true or false.")
    if name == "set_body_material":
        try:
            material = MaterialRef.model_validate(args["material_ref"])
        except ValidationError:
            reject("Use an exact material reference from search_materials this turn.")
        if (material.library_id, material.material_id) not in (materials or ()):
            reject("Use an exact material reference from search_materials this turn.")
        if not valid_preview_id(args["expected_change_id"]):
            reject("Use null to preview or use the exact change ID returned by the preview.")
    if name == "set_parameter":
        if not all(isinstance(v, str) and v.strip() for v in args.values()):
            reject("The parameter name and both expressions must be nonempty strings.")
        if parameters.get((target, args["name"])) != args["expected_expression"]:
            reject("Read list_parameters this turn and use the exact name and current expression.")
    if name in ("check_motion", "set_joint_limits"):
        ref = args["ref"]
        if (not isinstance(ref, dict) or set(ref) != set(REF_PROPERTIES)
                or not all(isinstance(v, str) for v in ref.values())
                or (args["assembly_path"] is not None and not isinstance(args["assembly_path"], str))
                or args["unit"] not in ("deg", "mm")
                or (ref["document_id"], ref["entity_token"], args["assembly_path"], args["unit"]) not in (joints or ())):
            reject("Use the exact hinge or slider reference, placement path and unit from list_joints this turn.")
        if name == "set_joint_limits":
            actions = [args["minimum"], args["maximum"]]
            if all(v == "keep" for v in actions) or not all(v in ("keep", "remove") or
                    (type(v) in (int, float) and abs(v) <= 1.7976931348623157e308) for v in actions):
                reject("Specify at least one finite bound or remove action. Use keep for the other bound.")
            reading = joints[(ref["document_id"], ref["entity_token"], args["assembly_path"], args["unit"])]
            if any(k in reading and reading[k] is None for k in ("minimum", "maximum")):
                reject("Fusion could not read the current limits. Inspect the joint before editing.")
        else:
            try:
                requested_positions(args)
            except ValueError as exc:
                reject(str(exc))
        target = ref["document_id"]
    if name == "check_assembly":
        checks = args["checks"]
        if checks is not None and not (isinstance(checks, list) and checks and all(check in CHECKS for check in checks)):
            reject("Use null for all assembly checks or a nonempty list of supported checks.")
    if name in ("check_target_interference", "select_entities", "get_bounding_boxes"):
        key = "targets" if name == "check_target_interference" else "refs"
        if name == "get_bounding_boxes":
            if type(args["offset"]) is not int or not 0 <= args["offset"] <= MAX_BOX_OFFSET:
                reject("Use a nonnegative page offset within the supported range.")
            if args[key] is None:
                return target
        if name == "select_entities" and type(args.get("append", False)) is not bool:
            reject("append must be true or false.")
        if not isinstance(args[key], list):
            reject(f"{key} must be an array of current-turn entity references.")
        if name != "select_entities" and not args[key]:
            reject("Provide at least one exact target reference.")
        for ref in args[key]:
            if (not isinstance(ref, dict) or set(ref) != set(REF_PROPERTIES)
                    or ref["document_id"] != target or not isinstance(ref["entity_token"], str)
                    or (target, ref["entity_token"]) not in refs):
                reject("Use exact references from this turn in the target design.")
        token_args = {"tokens": [ref["entity_token"] for ref in args[key]]}
        # Leave room in the adapter's 64 KiB WebSocket frame for routing metadata.
        if len(model_json(token_args).encode()) > 60 * 1024:
            reject("The target list exceeds the adapter message size. Use fewer or broader placements.")
    for key in (("occurrence_ref",) if name == "replace_component" else REF_KEYS.get(name, ())):
        ref = args[key]
        if name == "inspect_entity" and isinstance(ref, dict) and "file_id" in ref:
            if (set(ref) != set(FILE_REF_PROPERTIES)
                    or not all(isinstance(value, str) for value in ref.values())
                    or (ref["file_id"], ref["entity_token"]) not in (file_refs or ())):
                reject("Use an exact saved-file entity reference returned by a Fusion tool this turn.")
            return ref["file_id"]
        if (not isinstance(ref, dict) or set(ref) != set(REF_PROPERTIES)
                or not all(isinstance(v, str) for v in ref.values())
                or (ref["document_id"], ref["entity_token"]) not in refs):
            reject(f"{key} requires an exact entity reference returned by a Fusion tool this turn.")
        if target is not None and target != ref["document_id"]:
            reject("Both measurement references must belong to the same document.")
        target = ref["document_id"]
    return target


@dataclass
class PendingCall:
    run: str
    call: str
    events: asyncio.Queue = field(default_factory=asyncio.Queue)


def inspection_file_id(name, args):
    if name in ("get_design_summary", "list_design_configurations", "open_saved_design"):
        return args.get("file_id")
    if name == "inspect_entity":
        return args["ref"].get("file_id")
    return None


async def execute(store, session, run, name, args, target_name=None, assistant_text=None, joint_read=None, model_call_id=None,
                  *, configuration_continuation=None, allow_activation=False, mode: RunMode = "default"):
    if mode == "plan" and name not in PLAN_READ_TOOLS:
        preview = PLAN_PREVIEWS.get(name)
        if preview is None or preview[0] not in args or args[preview[0]] is not None:
            raise ToolError("This action is unavailable in Plan mode. Inspect the design and propose the change instead.",
                            "rejected_before_execution")
    if name == "check_assembly" and args["checks"] is not None:
        args = {**args, "checks": list(dict.fromkeys(args["checks"]))}
    if name == "list_component_links" and args["filter"] is None:
        args = {**args, "filter": "attention"}
    if name == "ask_user":
        # A result queued just before Fusion disconnected can leave the run waiting for Fusion.
        await store.run_state(run, "running")
    plan_ack = {"status": "updated"} if name == "update_plan" else None
    call = await store.add_call(run, name, args, assistant_text, target_name, model_call_id, completed_result=plan_ack)
    if call is None:
        raise RunError("run_canceled")
    event("tool.created", run_id=run, tool_call_id=call, tool=name)
    if plan_ack is not None:
        event("plan.updated", run_id=run, tool_call_id=call, steps=len(args["plan"]))
        return plan_ack
    if name == "ask_user":
        event("clarification.waiting", run_id=run, tool_call_id=call)
        result = await store.wait_for_clarification(run, call)
        if result is None:
            raise RunError("clarification_closed")
        return result
    if name in LOCAL_TOOLS:
        if not await store.dispatch(run, call):
            raise RunError("run_canceled")
        if name == "get_fusion_expression_reference":
            result = {"reference": EXPRESSION_REFERENCE}
        elif args.get("image_number") is not None:
            result = await store.history_image(run, args["turn"], args["image_number"])
        else:
            result = await store.history_page(run, args["turn"], args["offset"])
        if "error" in result:
            await store.call_state(call, "failed", error=result["error"])
            raise ToolError(result["error"], "history_read_failed")
        await store.call_state(call, "completed", result=result)
        return result
    file_id = inspection_file_id(name, args)
    if name in ("check_motion", "set_joint_limits"):
        target = args["ref"]["document_id"]
        arguments = {key: value for key, value in args.items() if key != "ref"}
        arguments["entity_token"] = args["ref"]["entity_token"]
        if name == "set_joint_limits":
            arguments["expected"] = {k: joint_read.get(k) for k in ("minimum", "maximum")}
        elif args.get("positions") is None:
            arguments.pop("positions", None)
        else:
            for key in RANGE_FIELDS:
                arguments.pop(key, None)
    elif name == "set_component_suppression":
        ref = args["ref"]
        target = ref["document_id"]
        arguments = {**{key: value for key, value in ref.items() if key != "document_id"}, "suppressed": args["suppressed"]}
    elif name == "replace_component":
        target = args["occurrence_ref"]["document_id"]
        arguments = {"entity_token": args["occurrence_ref"]["entity_token"],
                     "replacement_version_id": args["replacement_version_id"]}
    elif name == "switch_component_configuration":
        target = args["occurrence_ref"]["document_id"]
        arguments = {"entity_token": args["occurrence_ref"]["entity_token"], **args["configuration_ref"]}
    elif name == "update_component_link":
        target = args["occurrence_ref"]["document_id"]
        arguments = {"entity_token": args["occurrence_ref"]["entity_token"],
                     "expected_update_id": args["expected_update_id"]}
    elif name == "set_component_visibility":
        target = args["occurrence_ref"]["document_id"]
        arguments = {"entity_token": args["occurrence_ref"]["entity_token"], "visible": args["visible"]}
    elif name == "set_body_material":
        target = args["body_ref"]["document_id"]
        arguments = {"entity_token": args["body_ref"]["entity_token"],
                     "expected_change_id": args["expected_change_id"], **args["material_ref"]}
    elif name == "get_bounding_boxes":
        target = args["target_document_id"]
        references = args["refs"]
        arguments = {"tokens": None if references is None else [ref["entity_token"] for ref in references],
                     "offset": args["offset"]}
    elif name in BODY_TOPOLOGY_PAGES:
        target = args["body_ref"]["document_id"]
        arguments = {"entity_token": args["body_ref"]["entity_token"], "offset": args["offset"]}
    elif name == "list_sketch_entities":
        target = args["sketch_ref"]["document_id"]
        arguments = {"entity_token": args["sketch_ref"]["entity_token"], "filter": args["filter"], "offset": args["offset"]}
        if args.get("include_relationships", False):
            arguments["include_relationships"] = True
    elif name in ("check_target_interference", "select_entities"):
        key = "refs" if name == "select_entities" else "targets"
        target = args["target_document_id"]
        arguments = {"tokens": [ref["entity_token"] for ref in args[key]]}
        if name == "select_entities" and args.get("append", False):
            arguments["append"] = True
    elif name in ("measure_distance", "measure_angle"):
        target = args["first"]["document_id"]
        arguments = {"first_token": args["first"]["entity_token"], "second_token": args["second"]["entity_token"]}
    elif name == "inspect_entity":
        target = args["ref"].get("document_id")
        arguments = {"entity_token": args["ref"]["entity_token"]}
    elif name == "inspect_feature":
        target = args["feature_ref"]["document_id"]
        arguments = {"entity_token": args["feature_ref"]["entity_token"]}
    elif name == "get_design_summary":
        target = args.get("target_document_id")
        arguments = {}
    elif name == "list_design_configurations":
        target = None
        arguments = {"offset": args["offset"],
                      "expected_version_id": configuration_continuation["version_id"] if configuration_continuation else None}
    elif name == "get_physical_properties":
        target = args["target"]["document_id"]
        arguments = {key: value for key, value in args["target"].items() if key != "document_id"}
    elif name == "set_component_isolation":
        target = args["target"]["document_id"]
        arguments = {"entity_token": args["target"].get("entity_token")}
    else:
        target = args.get("target_document_id")
        arguments = {key: value for key, value in args.items() if key != "target_document_id"}
    if file_id is not None:
        arguments["file_id"] = file_id
    pending = PendingCall(run, call)
    session.pending = pending
    ids = {"v": 1, "run_id": run, "tool_call_id": call}
    last_socket = None
    waiting = False
    warning_ready = False
    decision_sent = False
    activation_ready = None
    resume_sent = None
    try:
        while True:
            socket = session.socket if session.snapshot is not None else None
            if socket is None and last_socket is None and await store.steering_pending(run):
                await store.call_state(call, "failed", error="superseded_by_steering")
                if waiting:
                    await store.run_state(run, "running")
                raise RunSteered()
            if socket is None and not waiting:
                if last_socket is not None:
                    await store.call_state(call, "unknown")
                await store.run_state(run, "waiting_for_fusion")
                waiting = True
            elif socket is not None and socket is not last_socket:
                if waiting:
                    await store.run_state(run, "running")
                    waiting = False
                if last_socket is None:
                    if not await store.dispatch(run, call):
                        raise RunError("run_canceled")
                    command = {"type": "execute_tool", "tool": name, "arguments": arguments}
                    if allow_activation and name == "select_entities":
                        command["allow_activation"] = True
                    if name == "list_sketches":
                        # Older adapters ignore optional command fields and return the legacy rows.
                        command["include_sketch_refs"] = True
                    if name == "list_timeline":
                        command["include_feature_refs"] = True
                        command["feature_ref_types"] = sorted(TIMELINE_FEATURE_TYPES)
                    if target is not None:
                        command["target_document_id"] = target
                else:
                    warning_ready = False
                    activation_ready = resume_sent = None
                    command = {"type": "get_tool_status"}
                last_socket = socket
                try:
                    frame = {**ids, **command}
                    await store.adapter_message("dispatch", frame)
                    event("adapter.send", run_id=run, tool_call_id=call, kind=command["type"], tool=name)
                    await socket.send_json(frame)
                except (OSError, WebSocketDisconnect, RuntimeError) as exc:
                    event("adapter.send_failed", run_id=run, tool_call_id=call, kind=command["type"], error_type=type(exc).__name__)
                    if session.socket is socket:
                        session.socket = None
                    continue

            if socket and warning_ready and not decision_sent:
                decision = await store.warning_decision(call)
                if decision:
                    try:
                        frame = {**ids, "type": "resolve_parameter_warning", "decision": decision}
                        await store.adapter_message("dispatch", frame)
                        await socket.send_json(frame)
                        decision_sent = True
                    except (OSError, WebSocketDisconnect, RuntimeError) as exc:
                        event("adapter.send_failed", run_id=run, tool_call_id=call, kind=frame["type"], error_type=type(exc).__name__)
                        if session.socket is socket:
                            session.socket = None
                        continue

            if socket and activation_ready is not None and activation_ready != resume_sent:
                action = await store.activation_action(run, call, activation_ready)
                if action == "canceled":
                    return None
                if action == "resume":
                    frame = {**ids, "type": "resume_tool", "activation_attempt": activation_ready}
                    try:
                        await store.adapter_message("dispatch", frame)
                        event("adapter.send", run_id=run, tool_call_id=call, kind=frame["type"], tool=name)
                        await socket.send_json(frame)
                        resume_sent = activation_ready
                    except (OSError, WebSocketDisconnect, RuntimeError) as exc:
                        event("adapter.send_failed", run_id=run, tool_call_id=call, kind=frame["type"],
                              error_type=type(exc).__name__)
                        if session.socket is socket:
                            session.socket = None
                        continue

            reply = await pending.events.get()
            if reply is None:
                continue
            source, message = reply
            kind = message["type"]
            if kind == "tool_received":
                if name == "select_entities" and source is not session.socket:
                    continue
                activation_ready = None
                await store.call_state(call, "received")
                continue
            if kind == "tool_status":
                error = "adapter_has_no_record"
            elif kind == "tool_result" and "result" in message:
                result = message["result"]
                result_arguments = arguments if name in ("set_joint_limits", "list_design_configurations") else args
                if name == "list_design_configurations" and configuration_continuation:
                    result_arguments = {**arguments, "expected_version": configuration_continuation["version"],
                                        "expected_total": configuration_continuation["total"]}
                if valid_result(name, result, target, result_arguments, file_id=file_id):
                    if name == "save_design":
                        status = result["status"]
                        document = result["document_name"]
                        reason = {
                            "first_save_required": f'Save “{document}” in Fusion first and choose its name and location.',
                            "read_only": f'“{document}” is read-only in Fusion.',
                            "refused": f'Fusion refused to save “{document}”.',
                        }.get(status)
                        if reason:
                            await store.call_state(call, "failed", result=result, error=reason)
                            raise ToolError(reason, status, result)
                        if status == "fusion_command_active":
                            await store.finish_edit(run, call, result, None,
                                f'Finish Fusion command {result["command_id"]} before saving “{document}”.')
                            return None
                        if status == "inspection_required":
                            await store.finish_edit(run, call, result, None,
                                f'Fusion accepted the save for “{document}”. The design still shows pending changes. '
                                'Inspect it in Fusion before saving again.', uncertain=True)
                            return None
                    if name == "select_entities" and result["status"] != "applied":
                        reason = ("Fusion refused the selection and restored the previous selection."
                                  if result["status"] == "restored" else
                                  "Fusion refused the selection and could not fully restore it. Report the observed selection.")
                        await store.call_state(call, "failed", result=result, error=reason)
                        raise ToolError(reason, result["status"], result)
                    if name == "set_joint_limits" and result["status"] != "applied":
                        if result["status"] == "restored":
                            await store.call_state(call, "failed", result=result, error=result["reason"])
                            raise ToolError(result["reason"], "restored", result)
                        await store.finish_edit(run, call, result, None,
                            f"Inspect the joint limits and assembly pose in {target_name}. {result['reason']}", uncertain=True)
                        return None
                    if name == "check_motion" and not result["restored"]:
                        await store.finish_edit(run, call, result, None,
                            f"Fusion could not verify restoration after the motion sweep in {target_name}. "
                            "Inspect the assembly position before retrying.")
                        return None
                    if name == "update_component_link" and result["status"] == "inspection_required":
                        moved = result["moved_placements"]
                        move_count = len(moved) + result["omitted_moved_placements"]
                        issue_count = len(result["issues"]) + result["omitted_issues"]
                        details = []
                        if not result["recompute_verified"]:
                            details.append("Fusion did not confirm the recompute.")
                        if move_count:
                            details.append(f"Placements that moved ({move_count}): " +
                                           (", ".join(moved[:3]) if moved else "see tool details") + ".")
                        if issue_count:
                            details.append(f"New diagnostics: {issue_count}.")
                        details.extend(f'{issue["feature"]} ({issue["severity"]}): {issue["message"]}'
                                       for issue in result["issues"][:2])
                        await store.finish_edit(run, call, result, None,
                            f'Fusion applied the link update in “{result["document_name"]}”, but the assembly needs '
                            'inspection before continuing or saving. ' + " ".join(details), uncertain=True)
                        return None
                    if name == "set_parameter" and result["status"] == "warning_pending":
                        warning = {**result, "document_name": target_name}
                        blocked = result.get("reason") in ("fusion_command_active", "fusion_event_unavailable",
                                                          "document_unavailable")
                        await store.record_warning(run, call, warning, retry=blocked and decision_sent)
                        # On reconnection a pending reply means Fusion still needs the decision.
                        decision_sent = decision_sent and warning_ready and not blocked
                        warning_ready = True
                        continue
                    if name == "set_parameter" and result["status"] not in ("applied", "kept"):
                        answer, error = edit_message(result, args["name"], target_name)
                        outcome = result["status"]
                        if ((outcome == "restored" and not result.get("decision"))
                                or outcome == "stale_expression"
                                or (outcome == "rejected" and result.get("reason") not in
                                    ("fusion_command_active", "edit_waiting_for_decision", "no_pending_edit"))):
                            reason = error or answer
                            await store.call_state(call, "failed", result=result, error=reason)
                            raise ToolError(reason, outcome, result)
                        await store.finish_edit(run, call, result, answer, error)
                        return None
                    if name == "get_bounding_boxes":
                        for row in result["items"]:
                            row.pop("requested_token_hash", None)
                    await store.call_state(call, "completed", result=result)
                    return result
                event("tool.invalid_result", run_id=run, tool_call_id=call, tool=name,
                      result_type=type(result).__name__, field_count=len(result) if isinstance(result, dict) else None)
                error = "invalid_tool_result"
            else:
                error = message.get("error") or message.get("code") or "invalid_tool_reply"
            if not isinstance(error, str):
                error = "invalid_tool_reply"
            if allow_activation and name == "select_entities" and kind == "tool_result" and error == "activation_required":
                if source is not session.socket:
                    continue
                attempt = message.get("activation_attempt")
                reason = message.get("activation_reason")
                if (type(attempt) is int and 1 <= attempt < 2**31 and reason in (
                        "target_inactive", "activation_failed", "fusion_command_active",
                        "document_unavailable", "fusion_event_unavailable")):
                    if await store.record_activation(run, call, attempt, reason, target_name or "Target design"):
                        activation_ready = attempt
                    continue
                error = "invalid_tool_reply"
            if target is not None and kind == "tool_result" and error == "document_closed":
                await store.target_closed(run, call, target_name)
                return None
            if target is not None and kind == "tool_result" and error == "document_unavailable":
                reason = "Fusion could not verify the target tab. Try again once the tab is available."
                await store.call_state(call, "failed", error=reason)
                raise ToolError(reason, "not_started")
            if name in EDIT_NOT_STARTED and kind == "tool_result" and "result" not in message:
                command_id = None
                if message.get("code") == "fusion_command_active":
                    command_id = message.get("command_id")
                elif "code" not in message:
                    # Older adapters reported the active command only in the error text.
                    legacy_prefix = EDIT_NOT_STARTED[name] + " finish Fusion command "
                    if error.startswith(legacy_prefix):
                        command_id = error.removeprefix(legacy_prefix)
                if isinstance(command_id, str):
                    command = f'Fusion command “{command_id}”' if command_id.strip() else "the active Fusion command"
                    outcome = {"status": "not_started", "reason": "fusion_command_active", "command_id": command_id}
                    await store.finish_edit(run, call, outcome, None,
                        f"Finish or cancel {command}, then retry. The operation did not start.")
                    return None
            if name == "save_design":
                if ((kind == "tool_result" and (error.startswith("Save did not start:") or error == "fusion_event_unavailable"))
                        or (kind == "error" and error in ("unknown_tool", "invalid_arguments"))):
                    await store.call_state(call, "failed", error=error)
                    raise ToolError(error, "not_started")
                await store.finish_edit(run, call, {"status": "inspection_required", "reason": error}, None,
                    f'Fusion could not confirm the save for “{target_name}”. '
                    'Check the design and its version in Fusion before saving again.', uncertain=True)
                return None
            if name == "select_entities":
                not_started = ((kind == "tool_result" and (error.startswith("Selection did not start:") or error == "fusion_event_unavailable"))
                               or (kind == "error" and error in ("unknown_tool", "invalid_arguments")))
                await store.call_state(call, "failed" if not_started else "unknown", error=error)
                raise ToolError(error, "not_started" if not_started else "selection_unverified")
            if name == "open_saved_design":
                if ((kind == "tool_result" and (error.startswith(EDIT_NOT_STARTED[name]) or error == "fusion_event_unavailable"))
                        or (kind == "error" and error in ("unknown_tool", "invalid_arguments"))):
                    await store.call_state(call, "failed", error=error)
                    raise ToolError(error, "not_started")
                subject = f'“{target_name}”' if target_name else "the saved design"
                await store.finish_edit(run, call, {"status": "inspection_required", "reason": error}, None,
                    f"Fusion could not confirm that {subject} opened. Check the active tab before retrying.",
                    uncertain=True)
                return None
            if (name == "set_component_suppression" and kind == "tool_result"
                    and message.get("code") == "suppression_rolled_back"):
                await store.call_state(call, "failed", error=error)
                raise ToolError(error, "restored")
            if name in ("replace_component", "set_component_suppression", "switch_component_configuration",
                        "insert_linked_component", "update_component_link", "set_component_visibility",
                        "set_component_isolation", "set_body_material"):
                if ((kind == "tool_result" and (error.startswith(EDIT_NOT_STARTED[name]) or error == "fusion_event_unavailable"))
                        or (kind == "error" and error in ("unknown_tool", "invalid_arguments"))):
                    await store.call_state(call, "failed", error=error)
                    raise ToolError(error, "not_started")
                if (name == "update_component_link" and args["expected_update_id"] is None
                        or name == "set_body_material" and args["expected_change_id"] is None):
                    await store.call_state(call, "failed", error=error)
                    raise ToolError(error, "read_failed")
                operation = {"replace_component": "replacement",
                             "insert_linked_component": "component insertion",
                             "set_component_suppression": "component suppression edit",
                             "switch_component_configuration": "configuration switch",
                             "set_component_visibility": "component visibility change",
                             "set_component_isolation": "component isolation change",
                             "set_body_material": "material assignment",
                             "update_component_link": "component link update"}[name]
                await store.finish_edit(run, call, {"status": "inspection_required", "reason": error}, None,
                    f"Fusion could not verify the {operation} in {target_name} ({error}). Inspect the assembly before retrying.",
                    uncertain=True)
                return None
            if name == "set_joint_limits":
                if ((kind == "tool_result" and (error.startswith(EDIT_NOT_STARTED[name]) or error == "fusion_event_unavailable"))
                        or (kind == "error" and error in ("unknown_tool", "invalid_arguments"))):
                    await store.call_state(call, "failed", error=error)
                    raise ToolError(error, "not_started")
                await store.finish_edit(run, call, {"status": "inspection_required", "reason": error}, None,
                    f"Fusion could not confirm the joint-limit edit in {target_name} ({error}). Inspect the joint before retrying.",
                    uncertain=True)
                return None
            if name == "check_motion":
                if ((kind == "tool_result" and (error.startswith(EDIT_NOT_STARTED[name]) or error == "fusion_event_unavailable"))
                        or (kind == "error" and error in ("unknown_tool", "invalid_arguments"))):
                    await store.call_state(call, "failed", error=error)
                    raise ToolError(error, "not_started")
                await store.finish_edit(run, call, {"status": "inspection_required", "reason": error}, None,
                    f"Fusion could not confirm restoration after the motion sweep in {target_name} ({error}). "
                    "Inspect the assembly position before retrying.", uncertain=True)
                return None
            if name == "set_parameter":
                message = f"Fusion could not confirm this edit ({error}). Inspect {args['name']} in {target_name} before retrying."
                await store.finish_edit(run, call, {"status": "inspection_required", "reason": error},
                                        None, message, uncertain=True)
                return None
            await store.call_state(call, "failed", error=error)
            raise ToolError(error, "read_failed")
    finally:
        if session.pending is pending:
            session.pending = None


async def finish_model_run(store, run, step, *, answer=None, error=None):
    if await store.run_state(run, "failed" if error else "completed", answer=answer, error=error, check_steering=True):
        if error:
            event("run.failed", run_id=run, error_type=error)
        return True
    store.set_answer_preview(run, "")
    event("model.superseded", run_id=run, step=step)
    return False


async def run_agent(store, client, model, session, run, prompt, starting_document=None, *,
                    reasoning_effort=None, allow_activation=False, images=(), mode: RunMode = "default", start_check=None):
    reasoning = {"reasoning": {"effort": reasoning_effort}} if reasoning_effort is not None else {}
    instructions, tools = (PLAN_INSTRUCTIONS, PLAN_TOOLS) if mode == "plan" else (INSTRUCTIONS, TOOLS)
    try:
        known_documents = {}
        known_refs = set()
        known_suppression_refs = set()
        known_files = {}
        known_materials = set()
        catalogue_files = set()
        configuration_pages = {}
        configuration_rows = {}
        known_file_refs = set()
        known_versions = set()
        known_joints = {}
        parameter_reads = {}
        if starting_document is not None:
            doc_id, doc_name = starting_document
            known_documents[doc_id] = doc_name
        else:
            doc_id = None
        inputs = await store.history(run)
        inputs.append({"role": "user", "content": model_json({"starting_document_id": doc_id})})
        inputs.append({"role": "user", "content": user_content(prompt, images)})
        image_cache = {}
        failures = 0
        work_steps = plan_attempts = 0
        has_plan = False

        def discard_proposal(step, progress_step):
            nonlocal plan_attempts, work_steps
            plan_attempts -= int(progress_step)
            work_steps -= int(not progress_step)
            store.set_answer_preview(run, "")
            event("model.superseded", run_id=run, step=step)

        # Superseded samples do not consume the tool allowance. Each is backed by a new steer.
        max_steps = MAX_WORK_STEPS + MAX_PLAN_UPDATES + MAX_STEERS
        for step in range(max_steps + 1):
            allow_work = work_steps < MAX_WORK_STEPS
            allow_progress = mode == "default" and plan_attempts < MAX_PLAN_UPDATES and (allow_work or has_plan)
            answer_required = failures >= 3 or step == max_steps or not (allow_work or allow_progress)
            available_tools = tools
            if mode == "default" and not answer_required:
                if not allow_progress:
                    available_tools = WORK_TOOLS
                elif not allow_work:
                    available_tools = PROGRESS_TOOLS
            model_inputs, image_refs = await prepare_image_inputs(inputs, store.image_payloads, image_cache)
            steers = await store.model_started(run, step, model_evidence(model_inputs))
            if steers is None:
                await store.finish_cancellation(run)
                return
            if steers:
                messages = [{"role": "user", "content": steer["prompt"]} for steer in steers]
                model_inputs = [*model_inputs, *messages]
                inputs.extend(messages)
            event("model.request", run_id=run, step=step, model=model)
            try:
                with tracing_step(store, run, step, image_refs=image_refs, start_check=start_check if step == 0 else None):
                    response, request_id = await stream_response(
                        client, lambda text: store.set_answer_preview(run, text),
                        model=model, instructions=instructions, input=model_inputs, tools=available_tools,
                        tool_choice="none" if answer_required else "auto", parallel_tool_calls=False,
                        store=False, include=["reasoning.encrypted_content"], **reasoning)
                if response is None:
                    raise RunError("incomplete_model_response")
            except (Exception, asyncio.CancelledError) as exc:
                outcome = {"error_type": type(exc).__name__, "http_status": getattr(exc, "status_code", None),
                           "request_id": getattr(exc, "request_id", None)}
                event("model.error", run_id=run, step=step, **outcome)
                await store.model_finished(run, step, outcome)
                if isinstance(exc, (APIError, RunError, json.JSONDecodeError)):
                    if isinstance(exc, APIError):
                        error = "model_provider_error"
                    else:
                        error = "incomplete_model_response"
                    if await finish_model_run(store, run, step, error=error):
                        return
                    continue
                raise
            usage = response.usage
            outcome = {"response_id": response.id, "request_id": request_id,
                       "model": response.model, "status": response.status,
                       "calls": [{"call_id": item.call_id, "name": item.name}
                                 for item in response.output if item.type == "function_call"],
                       "input_tokens": usage.input_tokens if usage else None,
                       "output_tokens": usage.output_tokens if usage else None,
                       "cached_tokens": getattr(usage.input_tokens_details, "cached_tokens", None) if usage else None,
                       "reasoning_tokens": getattr(usage.output_tokens_details, "reasoning_tokens", None) if usage else None}
            await store.model_finished(run, step, outcome)
            event("model.response", run_id=run, step=step, **outcome)
            if await store.steering_pending(run):
                store.set_answer_preview(run, "")
                event("model.superseded", run_id=run, step=step)
                continue
            if response.status != "completed":
                if await finish_model_run(store, run, step, error="incomplete_model_response"):
                    return
                continue
            calls = [item for item in response.output if item.type == "function_call"]
            if not calls:
                answer = final_answer(response)
                if await finish_model_run(store, run, step, answer=answer or None,
                                          error=None if answer else "empty_model_answer"):
                    return
                continue
            # Keep the original arguments for validation. Replay must be UTF-8 encodable by the SDK.
            replay_output = [
                item.model_copy(update={"arguments": item.arguments.encode("utf-8", "backslashreplace").decode("utf-8")})
                if item.type == "function_call" and re.search(r"[\ud800-\udfff]", item.arguments) else item
                for item in response.output
            ]
            progress_step = allow_progress and all(call.name == "update_plan" for call in calls)
            if progress_step:
                plan_attempts += 1
            else:
                work_steps += 1
            if answer_required or len(calls) != 1 or (not allow_work and not progress_step):
                if answer_required:
                    reason = "A final answer was required."
                elif len(calls) != 1:
                    reason = "Parallel tool calls are disabled."
                else:
                    reason = "The work tool limit was reached. Update the checklist or give the final answer."
                try:
                    for call in calls:
                        await store.reject_call(run, call.name, call.arguments, reason, response.output_text or None, call.call_id)
                except RunSteered:
                    discard_proposal(step, progress_step)
                    continue
                if answer_required:
                    error = "tool_recovery_limit" if failures >= 3 else "model_turn_limit"
                    if await finish_model_run(store, run, step, error=error):
                        return
                    continue
                inputs.extend(replay_output)
                for call in calls:
                    inputs.append({"type": "function_call_output", "call_id": call.call_id,
                                   "output": model_json({"error": reason, "execution": "rejected_before_execution"})})
                failures += int(not progress_step)
                if await store.finish_cancellation(run):
                    return
                continue
            proposed = calls[0]
            try:
                try:
                    args = json.loads(proposed.arguments)
                except (ValueError, RecursionError):
                    raise ToolError("Arguments must be a valid JSON object.", "rejected_before_execution")
                target = validate_call(proposed.name, args, known_documents, known_refs, parameter_reads,
                                       known_joints, known_versions, known_files, known_file_refs, known_suppression_refs,
                                       configuration_rows=configuration_rows, catalogue_files=catalogue_files,
                                       materials=known_materials)
                if proposed.name == "update_plan" and mode == "default" and not allow_progress:
                    raise ToolError("The checklist update limit was reached. Continue the work.", "rejected_before_execution")
                joint_read = (known_joints[(target, args["ref"]["entity_token"], args["assembly_path"], args["unit"])]
                              if proposed.name == "set_joint_limits" else None)
                target_names = known_files if inspection_file_id(proposed.name, args) is not None else known_documents
                continuation = None
                if proposed.name == "list_design_configurations" and args["offset"] > 0:
                    continuation = configuration_pages.get(target)
                    if continuation is None or args["offset"] != continuation["next_offset"]:
                        raise ToolError("Start configuration discovery at offset 0 and follow the returned next_offset.",
                                        "rejected_before_execution")
                result = await execute(store, session, run, proposed.name, args, target_names.get(target),
                                       response.output_text or None, joint_read, proposed.call_id,
                                       configuration_continuation=continuation, allow_activation=allow_activation, mode=mode)
            except RunSteered:
                discard_proposal(step, progress_step)
                continue
            except ToolError as exc:
                event("tool.failure", run_id=run, tool=proposed.name, execution=exc.output["execution"])
                if exc.output["execution"] == "rejected_before_execution":
                    try:
                        recorded = await store.reject_call(
                            run, proposed.name, proposed.arguments, str(exc), response.output_text or None, proposed.call_id)
                    except RunSteered:
                        discard_proposal(step, progress_step)
                        continue
                    if not recorded:
                        return
                if await store.finish_cancellation(run):
                    return
                if proposed.name == "set_joint_limits":
                    known_joints.clear()
                if proposed.name == "set_parameter":
                    parameter_reads.clear()
                if proposed.name == "list_design_configurations" and exc.output["execution"] == "read_failed":
                    configuration_pages.pop(args["file_id"], None)
                    configuration_rows.pop(args["file_id"], None)
                failures += int(not progress_step)
                inputs.extend(replay_output)
                inputs.append({"type": "function_call_output", "call_id": proposed.call_id,
                               "output": model_json(exc.output)})
                continue
            if result is None:  # The store already finalized this run.
                return
            if proposed.name == "update_plan":
                has_plan = True
            if proposed.name == "set_joint_limits":
                known_joints.clear()
            if proposed.name in CATALOGUE:
                for row in result["entries"]:
                    if row["kind"] == "design":
                        known_versions.add(row["version_id"])
                        known_files[row["file_id"]] = row["name"]
                        catalogue_files.add(row["file_id"])
            if proposed.name == "search_materials":
                known_materials.update((row["library_id"], row["material_id"]) for row in result["entries"])
            if proposed.name == "list_design_configurations":
                configuration_pages[target] = {key: result[key] for key in ("version_id", "version", "total", "next_offset")}
                version = result["version_id"]
                previous = configuration_rows.get(target)
                if previous is None or previous[0] != version:
                    configuration_rows[target] = (version, set())
                configuration_rows[target][1].update(row["row_id"] for row in result["configurations"])
            if proposed.name == "inspect_entity" and result["type"].rsplit("::", 1)[-1] == "Occurrence":
                properties = result.get("properties", {})
                file_id = properties.get("configuration_source_file_id")
                source_name = properties.get("configuration_source_name")
                if (properties.get("configured_occurrence") is True and isinstance(file_id, str) and file_id.strip()
                        and isinstance(source_name, str) and source_name.strip()):
                    known_files[file_id] = source_name
            if (proposed.name in ("replace_component", "set_component_suppression", "insert_linked_component")
                    or proposed.name == "switch_component_configuration" and result["status"] == "switched"
                    or proposed.name == "update_component_link" and result["status"] == "updated"):
                known_refs.clear()
                known_file_refs.clear()
                known_joints.clear()
                parameter_reads.clear()
            if proposed.name == "list_joints":
                if args["offset"] == 0:
                    known_joints = {k: v for k, v in known_joints.items() if k[0] != target}
                for joint in result["joints"]:
                    if joint.get("ref") and joint.get("motion"):
                        known_joints[(target, joint["ref"]["entity_token"], joint["assembly_path"], joint["motion"]["unit"])] = joint["motion"]
            if proposed.name == "list_parameters":
                if args["offset"] == 0:
                    parameter_reads = {k: v for k, v in parameter_reads.items() if k[0] != target}
                parameter_reads.update({(target, row["name"]): row["expression"] for row in result["parameters"]})
            if proposed.name == "set_parameter":
                parameter_reads.clear()
            if proposed.name == "list_open_documents":
                known_documents.update((doc["document_id"], doc["name"]) for doc in result["documents"])
            elif proposed.name in ("get_selection", "open_saved_design") and result["document_id"] is not None:
                known_documents[result["document_id"]] = result["document_name"]
            elif target is not None:
                name = result["name"] if proposed.name in ("get_design_summary", "list_design_configurations") else result.get("document_name")
                if name:
                    target_names[target] = name
            for ref in returned_refs(proposed.name, result):
                if ref and "suppression_id" in ref:
                    if "document_id" in ref:
                        known_suppression_refs.add((ref["document_id"], ref["suppression_id"]))
                elif ref and "file_id" in ref:
                    known_file_refs.add((ref["file_id"], ref["entity_token"]))
                elif ref:
                    known_refs.add((ref["document_id"], ref["entity_token"]))
            if await store.finish_cancellation(run):
                return
            inputs.extend(replay_output)
            output = model_json(result)
            if proposed.name == "read_chat_turn" and "image" in result:
                output = [text_part(output), ImagePart(result["image"], result["turn"])]
            inputs.append({"type": "function_call_output", "call_id": proposed.call_id,
                           "output": output})
        raise RunError("model_turn_limit")
    except RunError as exc:
        error = str(exc)
    except APIError as exc:
        log.warning("Run %s provider failure: %s", run, type(exc).__name__)
        error = "model_provider_error"
    except json.JSONDecodeError:
        error = "invalid_model_tool_arguments"
    except Exception:
        log.exception("Run %s failed", run)
        error = "backend_error"
    await store.run_state(run, "failed", error=error)
    event("run.failed", run_id=run, error_type=error)
