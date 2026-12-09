###############################################################################
#
# Tests for XlsxWriter.
#
# SPDX-License-Identifier: BSD-2-Clause
#
# Copyright (c), 2013-2026, John McNamara, jmcnamara@cpan.org
#

import unittest
import zipfile
from io import BytesIO
from xml.etree import ElementTree

from xlsxwriter.workbook import Workbook


def _chart_xml(data_bytes):
    # Return the first chart XML from an in-memory workbook or from an
    # already extracted chart XML file.
    if data_bytes.lstrip().startswith(b"<"):
        return data_bytes

    with zipfile.ZipFile(BytesIO(data_bytes)) as xlsx_file:
        return xlsx_file.read("xl/charts/chart1.xml")


def _series_caches(data_bytes, tag):
    # Return the cached points for each series for a give c:cat, c:val,
    # c:xVal or c:yVal element as a dict of {index: value}.
    root = ElementTree.fromstring(_chart_xml(data_bytes))

    caches = []
    for element in root.iter():
        if element.tag.rsplit("}", 1)[-1] != "ser":
            continue

        for child in element:
            if child.tag.rsplit("}", 1)[-1] != tag:
                continue

            for ref in child.iter():
                if ref.tag.rsplit("}", 1)[-1] != "numCache":
                    continue

                points = {}
                for point in ref:
                    if point.tag.rsplit("}", 1)[-1] != "pt":
                        continue
                    index = int(point.attrib["idx"])
                    value = next(
                        item.text
                        for item in point
                        if item.tag.rsplit("}", 1)[-1] == "v"
                    )
                    points[index] = value

                caches.append(points)

    return caches


def _series_formulas(data_bytes, tag):
    # Return the range formula for each series for a given element.
    root = ElementTree.fromstring(_chart_xml(data_bytes))

    formulas = []
    for element in root.iter():
        if element.tag.rsplit("}", 1)[-1] != "ser":
            continue

        for child in element:
            if child.tag.rsplit("}", 1)[-1] != tag:
                continue

            for ref in child.iter():
                if ref.tag.rsplit("}", 1)[-1] != "f":
                    continue
                formulas.append(ref.text)

    return formulas


class TestChartDataCache(unittest.TestCase):
    """
    Test that chart caches keep series data and scatter points distinct.

    """

    def test_user_data_is_not_shared_between_series(self):
        """User data for one series must not feed another series."""
        data = BytesIO()
        workbook = Workbook(data)
        worksheet = workbook.add_worksheet()

        worksheet.write_column("A1", [1, 2, 3])
        worksheet.write_column("B1", [10, 20, 30])

        chart = workbook.add_chart({"type": "line"})
        chart.add_series(
            {
                "values": "=Sheet1!$B$1:$B$3",
                "values_data": [99, 98, 97],
            }
        )
        chart.add_series({"values": "=Sheet1!$B$1:$B$3"})

        worksheet.insert_chart("E2", chart)
        workbook.close()

        caches = _series_caches(data.getvalue(), "val")
        self.assertEqual(caches[0], {0: "99", 1: "98", 2: "97"})
        self.assertEqual(caches[1], {0: "10", 1: "20", 2: "30"})

    def test_user_data_is_not_cached_across_charts(self):
        """User data in one chart must not become the cache of another."""
        data = BytesIO()
        workbook = Workbook(data)
        worksheet = workbook.add_worksheet()

        worksheet.write_column("A1", [1, 2, 3])
        worksheet.write_column("B1", [10, 20, 30])

        chart1 = workbook.add_chart({"type": "line"})
        chart1.add_series(
            {
                "values": "=Sheet1!$B$1:$B$3",
                "values_data": [99, 98, 97],
            }
        )

        chart2 = workbook.add_chart({"type": "line"})
        chart2.add_series({"values": "=Sheet1!$B$1:$B$3"})

        worksheet.insert_chart("E2", chart1)
        worksheet.insert_chart("E18", chart2)
        workbook.close()

        with zipfile.ZipFile(BytesIO(data.getvalue())) as xlsx_file:
            chart1_xml = xlsx_file.read("xl/charts/chart1.xml")
            chart2_xml = xlsx_file.read("xl/charts/chart2.xml")

        self.assertEqual(
            _series_caches(chart1_xml, "val")[0],
            {0: "99", 1: "98", 2: "97"},
        )
        self.assertEqual(
            _series_caches(chart2_xml, "val")[0],
            {0: "10", 1: "20", 2: "30"},
        )
    def test_late_correction_is_reflected_in_cache(self):
        """A corrected measurement written after the chart is cached."""
        data = BytesIO()
        workbook = Workbook(data)
        worksheet = workbook.add_worksheet()

        worksheet.write_column("A1", [1, 2, 3])
        worksheet.write_column("B1", [10, 20, 30])

        chart = workbook.add_chart({"type": "line"})
        chart.add_series({"values": "=Sheet1!$B$1:$B$3"})
        worksheet.insert_chart("E2", chart)

        # Late correction of the second measurement run.
        worksheet.write("B2", 200)
        workbook.close()

        self.assertEqual(
            _series_caches(data.getvalue(), "val")[0],
            {0: "10", 1: "200", 2: "30"},
        )

    def test_formatted_blank_is_missing_and_zero_is_measured(self):
        """A formatted blank is missing data while a written zero is real."""
        data = BytesIO()
        workbook = Workbook(data)
        worksheet = workbook.add_worksheet()
        blank_format = workbook.add_format({"bold": True})

        worksheet.write_column("A1", [0, 10, 0, 30])
        worksheet.write_blank("A2", None, blank_format)

        chart = workbook.add_chart({"type": "line"})
        chart.add_series({"values": "=Sheet1!$A$1:$A$4"})
        worksheet.insert_chart("E2", chart)
        workbook.close()

        self.assertEqual(
            _series_caches(data.getvalue(), "val")[0],
            {0: "0", 2: "0", 3: "30"},
        )

    def test_scatter_drops_points_missing_either_axis(self):
        """A scatter point needs both its X and Y measurement runs."""
        data = BytesIO()
        workbook = Workbook(data)
        worksheet = workbook.add_worksheet()

        worksheet.write_column("A1", [1, 2, None, 4])
        worksheet.write_column("B1", [10, 20, 30, 40])

        chart = workbook.add_chart({"type": "scatter"})
        chart.add_series(
            {
                "categories": "=Sheet1!$A$1:$A$4",
                "values": "=Sheet1!$B$1:$B$4",
            }
        )
        worksheet.insert_chart("F2", chart)
        workbook.close()

        x_cache = _series_caches(data.getvalue(), "xVal")[0]
        y_cache = _series_caches(data.getvalue(), "yVal")[0]

        self.assertEqual(x_cache, {0: "1", 1: "2", 3: "4"})
        self.assertEqual(y_cache, {0: "10", 1: "20", 3: "40"})
        self.assertEqual(set(x_cache), set(y_cache))

    def test_scatter_y_gap_does_not_shift_x_positions(self):
        """A missing Y measurement must not shift the X point positions."""
        data = BytesIO()
        workbook = Workbook(data)
        worksheet = workbook.add_worksheet()

        worksheet.write_column("A1", [1, 2, 3, 4])
        worksheet.write_column("B1", [10, None, 30, 40])

        chart = workbook.add_chart({"type": "scatter"})
        chart.add_series(
            {
                "categories": "=Sheet1!$A$1:$A$4",
                "values": "=Sheet1!$B$1:$B$4",
            }
        )
        worksheet.insert_chart("F2", chart)
        workbook.close()

        x_cache = _series_caches(data.getvalue(), "xVal")[0]
        y_cache = _series_caches(data.getvalue(), "yVal")[0]

        self.assertEqual(x_cache, {0: "1", 2: "3", 3: "4"})
        self.assertEqual(y_cache, {0: "10", 2: "30", 3: "40"})
        self.assertEqual(set(x_cache), set(y_cache))

    def test_same_name_series_keep_separate_caches(self):
        """Two store series with the same name keep their own values."""
        data = BytesIO()
        workbook = Workbook(data)
        store_a = workbook.add_worksheet("Store A")
        store_b = workbook.add_worksheet("Store B")

        for worksheet, values in ((store_a, [10, 20, 30]), (store_b, [1, 2, 3])):
            worksheet.write_column("A1", [1, 2, 3])
            worksheet.write_column("B1", values)
            worksheet.write("D1", "Same name")

        chart = workbook.add_chart({"type": "scatter"})
        chart.add_series(
            {
                "name": "='Store A'!$D$1",
                "categories": "='Store A'!$A$1:$A$3",
                "values": "='Store A'!$B$1:$B$3",
            }
        )
        chart.add_series(
            {
                "name": "='Store B'!$D$1",
                "categories": "='Store B'!$A$1:$A$3",
                "values": "='Store B'!$B$1:$B$3",
            }
        )
        store_a.insert_chart("F2", chart)
        workbook.close()

        formulas = _series_formulas(data.getvalue(), "yVal")
        self.assertEqual(formulas, ["'Store A'!$B$1:$B$3", "'Store B'!$B$1:$B$3"])

        caches = _series_caches(data.getvalue(), "yVal")
        self.assertEqual(caches[0], {0: "10", 1: "20", 2: "30"})
        self.assertEqual(caches[1], {0: "1", 1: "2", 2: "3"})

    def test_equal_values_in_distinct_runs_keep_row_positions(self):
        """Equal X/Y values from different rows keep their own positions."""
        data = BytesIO()
        workbook = Workbook(data)
        worksheet = workbook.add_worksheet()

        # Two distinct measurement runs with identical values.
        worksheet.write_column("A1", [5, 9, 9, 9, 5])
        worksheet.write_column("B1", [7, 4, 9, 9, 7])

        chart = workbook.add_chart({"type": "scatter"})
        chart.add_series(
            {
                "categories": "=Sheet1!$A$2:$A$3",
                "values": "=Sheet1!$B$2:$B$3",
            }
        )
        chart.add_series(
            {
                "categories": "=Sheet1!$A$1:$A$1",
                "values": "=Sheet1!$B$1:$B$1",
            }
        )
        worksheet.insert_chart("F2", chart)
        workbook.close()

        x_cache = _series_caches(data.getvalue(), "xVal")
        y_cache = _series_caches(data.getvalue(), "yVal")

        self.assertEqual(x_cache[0], {0: "9", 1: "9"})
        self.assertEqual(x_cache[1], {0: "5"})
        self.assertEqual(y_cache[0], {0: "4", 1: "9"})
        self.assertEqual(y_cache[1], {0: "7"})

        x_formulas = _series_formulas(data.getvalue(), "xVal")
        y_formulas = _series_formulas(data.getvalue(), "yVal")
        self.assertEqual(x_formulas, ["Sheet1!$A$2:$A$3", "Sheet1!$A$1:$A$1"])
        self.assertEqual(y_formulas, ["Sheet1!$B$2:$B$3", "Sheet1!$B$1:$B$1"])


if __name__ == "__main__":
    unittest.main()
