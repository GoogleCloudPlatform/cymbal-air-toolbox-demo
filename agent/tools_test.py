# Copyright 2026 Google LLC
#
# Licensed under the Apache License, Version 2.0 (the "License");
# you may not use this file except in compliance with the License.
# You may obtain a copy of the License at
#
#     https://www.apache.org/licenses/LICENSE-2.0
#
# Unless required by applicable law or agreed to in writing, software
# distributed under the License is distributed on an "AS IS" BASIS,
# WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
# See the License for the specific language governing permissions and
# limitations under the License.

from .tools import parse_rows


def test_parse_rows_accepts_list_object_and_null():
    # Shapes returned by Toolbox over MCP for many, one and no rows.
    assert parse_rows('[{"id": 1}, {"id": 2}]') == [{"id": 1}, {"id": 2}]
    assert parse_rows('{"id": 1}') == [{"id": 1}]
    assert parse_rows("null") == []


def test_parse_rows_passes_json_options():
    assert parse_rows('{"n": 1}', object_hook=lambda d: {**d, "x": True}) == [
        {"n": 1, "x": True}
    ]
