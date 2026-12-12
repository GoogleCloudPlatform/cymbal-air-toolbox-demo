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

import csv
import os
import re

from models import Amenity, Policy

from .run_generate_embeddings import EMBEDDING_MODEL_NAME

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))

# Size of the `embedding` columns created by run_database_init.py.
EMBEDDING_DIMENSION = 3072


def test_tools_yaml_embeds_queries_with_dataset_model():
    """Queries must be embedded with the model that embedded the datasets."""
    with open(os.path.join(ROOT, "tools.yaml")) as f:
        block = re.search(r"^embeddingModels:\n((?:[ ].*\n)+)", f.read(), re.M)
    assert block is not None
    models = re.findall(r"^\s+model:\s*(\S+)", block.group(1), re.M)
    assert models == [EMBEDDING_MODEL_NAME]


def test_dataset_embeddings_fit_database_columns():
    with open(os.path.join(ROOT, "data", "amenity_dataset.csv")) as f:
        amenities = [Amenity.model_validate(line) for line in csv.DictReader(f)]
    with open(os.path.join(ROOT, "data", "cymbalair_policy.csv")) as f:
        policies = [Policy.model_validate(line) for line in csv.DictReader(f)]
    embeddings = [a.embedding for a in amenities] + [p.embedding for p in policies]
    assert embeddings
    for embedding in embeddings:
        assert embedding is not None
        assert len(embedding) == EMBEDDING_DIMENSION
