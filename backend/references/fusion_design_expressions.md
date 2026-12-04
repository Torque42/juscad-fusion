# Numeric parameter expressions in Fusion Design

The expression field holds the right-hand side. For a length parameter named gear_width, enter `2 * plate_thickness`. Fusion evaluates it whenever plate_thickness changes.

| Intended result | Example expression | Unit rule |
| --- | --- | --- |
| Fixed length | `10 mm` | Include the unit to avoid relying on document defaults. |
| Fixed tooth count | `24` | A count is unitless. |
| Clearance on both sides | `(slot_width - tab_width) / 2` | Both widths are lengths. Dividing by a scalar gives a length. |
| Pitch count | `span / pitch` | Dividing a length by a length gives a unitless ratio. |
| Projected length | `arm_length * cos(30 deg)` | Cosine takes an angle and returns a scalar. |
| Count based on plate width | `if(plate_width < 100 mm; 4; 6)` | Compare compatible units. Both possible results are counts. |

Use parentheses to group arithmetic and `^` for powers. Separate function arguments with a semicolon. In conditional tests, use `==` for equality and `<>` for inequality. Use the exact spelling of parameters from the target design. The expression’s result must match the target parameter’s unit type.

[Autodesk Design parameter reference](https://help.autodesk.com/cloudhelp/ENU/Fusion-Model/files/GUID-76272551-3275-46C4-AE4D-10D58B408C20.htm) · [Equations and conditionals](https://help.autodesk.com/cloudhelp/ENU/Fusion-Model/files/SLD-MODIFY-PARAMETERS.htm)
