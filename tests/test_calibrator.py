import unittest

import pen_display_calibrator as pdc


class TestCalibrationMath(unittest.TestCase):
    def test_fit_axis_recovers_shifted_and_scaled_bounds(self) -> None:
        old_min, old_max = 0, 58752
        targets = [0.10, 0.90, 0.90, 0.10, 0.50]
        true_min, true_max = -600, 57800
        measured = [
            ((true_min + t * (true_max - true_min)) - old_min) / (old_max - old_min)
            for t in targets
        ]

        new_min, new_max, rms = pdc.fit_axis(targets, measured, old_min, old_max)

        self.assertEqual(new_min, true_min)
        self.assertEqual(new_max, true_max)
        self.assertLess(rms, 1e-6)

    def test_fit_axis_supports_iterative_refinement_from_nonzero_min(self) -> None:
        old_min, old_max = -120, 58600
        targets = [0.10, 0.90, 0.90, 0.10, 0.50]
        true_min, true_max = 40, 58558
        measured = [
            ((true_min + t * (true_max - true_min)) - old_min) / (old_max - old_min)
            for t in targets
        ]

        new_min, new_max, rms = pdc.fit_axis(targets, measured, old_min, old_max)

        self.assertEqual(new_min, true_min)
        self.assertEqual(new_max, true_max)
        self.assertLess(rms, 1e-6)

    def test_fit_axis_rejects_degenerate_clicks(self) -> None:
        targets = [0.10, 0.90, 0.90, 0.10, 0.50]
        measured = [0.50, 0.50, 0.50, 0.50, 0.50]

        with self.assertRaises(ValueError):
            pdc.fit_axis(targets, measured, 0, 58752)


class TestHelpers(unittest.TestCase):
    def test_extract_ron_block_handles_nested_parentheses(self) -> None:
        ron = """
        {
            "Tablet Monitor Pen": (
                state: Enabled,
                map_to_output: Some("HDMI-A-2"),
            ),
        }
        """
        block = pdc._extract_ron_block(ron, "Tablet Monitor Pen")
        self.assertIsNotNone(block)
        self.assertIn('map_to_output: Some("HDMI-A-2")', block)

    def test_build_hwdb_content_formats_evdev_abs_rules(self) -> None:
        tablet = pdc.TabletDevice(
            event_path="/dev/input/event28",
            name="Tablet Monitor Pen",
            modalias="input:b0003v256Cp006De0111-e0,1,3,4,k140,ra0,1",
            hid_driver_dir=None,
            hid_device_id=None,
        )
        content = pdc.build_hwdb_content(
            tablet,
            new_min_x=-50,
            new_max_x=58500,
            new_min_y=40,
            new_max_y=32450,
            old_abs={"min_x": 0, "max_x": 58752, "min_y": 0, "max_y": 33048},
        )
        self.assertIn(f"evdev:{tablet.modalias}\n", content)
        self.assertIn(" EVDEV_ABS_00=-50:58500\n", content)
        self.assertIn(" EVDEV_ABS_01=40:32450\n", content)


if __name__ == "__main__":
    unittest.main()
