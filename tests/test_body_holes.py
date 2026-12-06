import math
import unittest
from itertools import count

from adapter.JusCADAdapter.body_holes import list_body_holes
from adapter.JusCADAdapter.body_topology import PAGE_SIZE
from adapter.JusCADAdapter.inspection import InspectionError
from adapter.JusCADAdapter.result_budget import MAX_BYTES, json_size


TOPOLOGY_IDS = count(1)


class Geometry:
    def __init__(self, **fields):
        self.__dict__.update(fields)


class Collection:
    def __init__(self, rows):
        self.rows = rows
        self.count = len(rows)

    def __iter__(self):
        return iter(self.rows)

    def item(self, index):
        return self.rows[index]


def point(x, y, z):
    return Geometry(x=x, y=y, z=z)


def face(kind, normal, sample, **fields):
    return Geometry(objectType="BRepFace", tempId=next(TOPOLOGY_IDS), geometry=Geometry(objectType=kind, **fields), pointOnFace=sample,
                    evaluator=Geometry(getNormalAtPoint=lambda _: (True, normal)))


def perimeter(plane, x, z, *, top, adjoining_normal, adjoining_height, kind, reversed_curve=False):
    adjoining = face(kind, adjoining_normal, point(x + 2, 0, z + adjoining_height))
    tangent = point(0, 1 if top != reversed_curve else -1, 0)
    evaluator = Geometry(getParameterAtPoint=lambda _: (True, 0), getTangent=lambda _: (True, tangent))
    edge = Geometry(tempId=next(TOPOLOGY_IDS), faces=Collection([plane, adjoining]),
                    geometry=Geometry(objectType="Line3D", evaluator=evaluator),
                    isDegenerate=False, isParamReversed=reversed_curve, pointOnEdge=point(x + 2, 0, z))
    return Geometry(isOuter=True, coEdges=Collection([Geometry(edge=edge, isOpposedToEdge=False)])), adjoining


def cylinder(token, x, *, blind=False, external=False, sealed=False):
    axis = point(0, 0, 1)
    wall = face("Cylinder", point(1 if external else -1, 0, 0), point(x + 1, 0, 1),
                axis=axis, origin=point(x, 0, 0), radius=1)
    wall.entityToken = token
    wall.assemblyContext = None
    wall.shell = Geometry(isVoid=sealed)
    edges = []
    for is_bottom in (True, False):
        z = 0 if is_bottom else 3
        cap = blind and is_bottom
        normal = point(0, 0, 1 if cap or not is_bottom else -1)
        plane = face("Plane", normal, point(x + 2, 0, z))
        edge = Geometry(geometry=Geometry(objectType="Circle3D", radius=1, center=point(x, 0, z), normal=axis),
                        length=math.tau, tempId=next(TOPOLOGY_IDS), faces=Collection([wall, plane]))
        loop = Geometry(isOuter=cap, coEdges=Collection([Geometry(edge=edge)]))
        if cap:
            loops = [loop]
        else:
            outer, _ = perimeter(plane, x, z, top=not is_bottom, adjoining_normal=point(1, 0, 0),
                                 adjoining_height=-1 if not is_bottom else 1, kind="Plane")
            loops = [outer, loop]
        plane.loops = Collection(loops)
        edges.append(edge)
    wall.edges = Collection(edges)
    return wall


class BodyHoleTests(unittest.TestCase):
    def set_body(self, faces, *, solid=True):
        root = Geometry()
        body = Geometry(objectType="BRepBody", parentComponent=root, assemblyContext=None, isSolid=solid,
                        faces=Collection(faces))
        entities = {wall.entityToken: [wall] for wall in faces if hasattr(wall, "entityToken")}
        entities["body"] = [body]
        design = Geometry(rootComponent=root, findEntityByToken=lambda token: entities.get(token, []))
        self.doc = Geometry(design=design)

    def read(self, offset=0, token="body"):
        return list_body_holes(self.doc, "doc", token, offset)

    def test_classification_axis_and_unreadable_evidence(self):
        trimmed = cylinder("trimmed", 40)
        trimmed.edges.item(0).length = 1
        self.set_body([cylinder("through", 0), cylinder("blind", 10, blind=True),
                       cylinder("boss", 20, external=True), cylinder("void", 30, sealed=True), trimmed, Geometry()])
        result = self.read()
        self.assertEqual((result["total"], result["unclassified_walls"], result["unreadable_faces"]), (2, 1, 1))
        through, blind = result["items"]
        self.assertEqual((through["type"], through["opening_centers_mm"], through["axis"]),
                         ("through", [[0, 0, 0], [0, 0, 30]], [0, 0, 1]))
        self.assertEqual((blind["type"], blind["opening_centers_mm"], blind["axis"]),
                         ("blind", [[100, 0, 30]], [0, 0, -1]))
        self.assertEqual((blind["diameter_mm"], blind["depth_mm"], blind["ref"]["entity_token"]), (20, 30, "blind"))

    def test_recess_wall_and_tangent_exterior_are_distinguished(self):
        recessed = cylinder("recessed", 0)
        counterbored = cylinder("counterbored", 5)
        rounded = cylinder("rounded", 10)
        imprinted = cylinder("imprinted", 20)
        plane = recessed.edges.item(1).faces.item(1)
        plane.loops.rows[0], _ = perimeter(plane, 0, 3, top=True, adjoining_normal=point(-1, 0, 0),
                                           adjoining_height=1, kind="Plane", reversed_curve=True)
        plane = counterbored.edges.item(1).faces.item(1)
        plane.loops.rows[0], _ = perimeter(plane, 5, 3, top=True, adjoining_normal=point(1, 0, 0),
                                           adjoining_height=1, kind="Cylinder")
        edge = plane.loops.item(0).coEdges.item(0).edge
        edge.pointOnEdge = point(3, 0, 3)
        edge.geometry = Geometry(objectType="Circle3D", center=point(5, 0, 3), radius=2)
        edge.length = 2 * math.tau
        plane = rounded.edges.item(1).faces.item(1)
        plane.loops.rows[0], _ = perimeter(plane, 10, 3, top=True, adjoining_normal=point(0, 0, 1),
                                           adjoining_height=-1, kind="Torus")
        plane = imprinted.edges.item(1).faces.item(1)
        plane.loops.rows[0], coplanar = perimeter(plane, 20, 3, top=True, adjoining_normal=point(0, 0, 1),
                                                  adjoining_height=0, kind="Plane")
        outer, _ = perimeter(coplanar, 20, 3, top=True, adjoining_normal=point(1, 0, 0),
                             adjoining_height=-1, kind="Cylinder")
        coplanar.loops = Collection([outer])
        self.set_body([recessed, counterbored, rounded, imprinted])
        result = self.read()
        self.assertEqual((result["total"], result["unclassified_walls"], result["unreadable_faces"]), (2, 2, 0))
        self.assertEqual([item["ref"]["entity_token"] for item in result["items"]], ["rounded", "imprinted"])

    def test_pagination_and_large_reference_do_not_lose_holes(self):
        large = cylinder("孔" * MAX_BYTES, 0)
        self.set_body([large, *[cylinder(str(index), index + 1) for index in range(PAGE_SIZE)]])
        first = self.read()
        self.assertLessEqual(json_size(first), MAX_BYTES)
        self.assertIsNone(first["items"][0]["ref"])
        self.assertEqual((first["total"], first["next_offset"]), (PAGE_SIZE + 1, PAGE_SIZE))
        last = self.read(first["next_offset"])
        self.assertEqual([item["ref"]["entity_token"] for item in last["items"]], [str(PAGE_SIZE - 1)])
        self.assertIsNone(last["next_offset"])
        self.assertEqual(self.read(PAGE_SIZE + 1)["items"], [])

    def test_wrong_scope_and_stale_ref(self):
        self.set_body([cylinder("wall", 0)], solid=False)
        for token, code in (("body", "expected_solid_body"), ("wall", "expected_body"), ("stale", "entity_stale")):
            with self.assertRaisesRegex(InspectionError, code):
                self.read(token=token)
