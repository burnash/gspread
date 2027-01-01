from copy import deepcopy
from unittest.mock import Mock

import pytest

from gspread.http_client import HTTPClient
from gspread.spreadsheet import Spreadsheet
from gspread.utils import Dimension
from gspread.worksheet import ValueRange, Worksheet


@pytest.fixture
def worksheet():
    client = Mock(spec=HTTPClient)
    client.values_get.return_value = {
        "range": "Demo!B2:C3",
        "majorDimension": "ROWS",
        "values": [["total"]],
    }
    client.fetch_sheet_metadata.return_value = {
        "sheets": [
            {
                "properties": {"title": "Demo"},
                "merges": [
                    {
                        "startRowIndex": 1,
                        "endRowIndex": 3,
                        "startColumnIndex": 1,
                        "endColumnIndex": 3,
                    }
                ],
            }
        ]
    }
    sheet = Worksheet(
        Mock(spec=Spreadsheet),
        {"sheetId": 0, "title": "Demo"},
        "synthetic-spreadsheet",
        client,
    )
    return sheet, client


@pytest.mark.parametrize("method", ["get", "get_values", "get_all_values"])
@pytest.mark.parametrize("pad_values", [False, True])
@pytest.mark.parametrize("major_dimension", [None, Dimension.rows])
def test_get_combines_trailing_cells_with_maintain_size(
    worksheet, method, pad_values, major_dimension
):
    sheet, client = worksheet
    api_values = client.values_get.return_value["values"]
    metadata = deepcopy(client.fetch_sheet_metadata.return_value)

    result = getattr(sheet, method)(
        "B2:C3",
        major_dimension=major_dimension,
        maintain_size=True,
        combine_merged_cells=True,
        pad_values=pad_values,
    )

    assert result == [["total", "total"], ["total", "total"]]
    if method == "get":
        assert isinstance(result, ValueRange)
        assert result.range == "Demo!B2:C3"
        assert result.major_dimension == "ROWS"
    else:
        assert isinstance(result, list)
        assert not isinstance(result, ValueRange)
    assert api_values == [["total"]]
    assert client.fetch_sheet_metadata.return_value == metadata
    client.values_get.assert_called_once_with(
        "synthetic-spreadsheet",
        "'Demo'!B2:C3",
        params={
            "majorDimension": major_dimension,
            "valueRenderOption": None,
            "dateTimeRenderOption": None,
        },
    )
    client.fetch_sheet_metadata.assert_called_once_with("synthetic-spreadsheet")


@pytest.mark.parametrize(
    "range_name, expected",
    [("B2:B3", [["total"], ["total"]]), ("B2:C2", [["total", "total"]])],
)
def test_get_clips_combined_cells_to_maintained_range(worksheet, range_name, expected):
    sheet, client = worksheet
    client.values_get.return_value["range"] = f"Demo!{range_name}"

    result = sheet.get(range_name, maintain_size=True, combine_merged_cells=True)

    assert result == expected
    assert result.range == f"Demo!{range_name}"


@pytest.mark.parametrize(
    "combine, maintain, expected",
    [(False, True, [["total", ""], ["", ""]]), (True, False, [["total"]])],
)
def test_get_keeps_other_merge_and_size_modes(worksheet, combine, maintain, expected):
    sheet, client = worksheet

    assert (
        sheet.get("B2:C3", combine_merged_cells=combine, maintain_size=maintain)
        == expected
    )
    assert client.fetch_sheet_metadata.call_count == int(combine)


@pytest.mark.parametrize("range_name", [None, "B:C", "NamedRange"])
def test_get_maintain_size_still_requires_bounded_a1_range(worksheet, range_name):
    sheet, client = worksheet
    client.fetch_sheet_metadata.return_value["namedRanges"] = [
        {
            "name": "NamedRange",
            "range": {
                "startRowIndex": 1,
                "endRowIndex": 3,
                "startColumnIndex": 1,
                "endColumnIndex": 3,
            },
        }
    ]

    assert sheet.get(range_name, maintain_size=True, combine_merged_cells=True) == [
        ["total"]
    ]


def test_get_does_not_copy_merge_with_top_left_outside_range(worksheet):
    sheet, client = worksheet
    values = [["", "next"], ["last", "end"]]
    client.values_get.return_value.update(range="Demo!C3:D4", values=values)

    assert sheet.get("C3:D4", maintain_size=True, combine_merged_cells=True) == values


def test_get_preserves_fully_returned_columns(worksheet):
    sheet, client = worksheet
    values = [["a", "b"], ["c", "d"]]
    client.values_get.return_value.update(majorDimension="COLUMNS", values=values)
    client.fetch_sheet_metadata.return_value["sheets"][0]["merges"] = []

    result = sheet.get(
        "B2:C3",
        major_dimension=Dimension.cols,
        maintain_size=True,
        combine_merged_cells=True,
    )

    assert result == values
    assert result.major_dimension == "COLUMNS"
