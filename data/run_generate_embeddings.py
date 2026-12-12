# Copyright 2023 Google LLC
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

import asyncio
import csv

from google import genai
from google.genai import types

from models import Amenity, Policy

# Must match the model of the `embeddingModels` entry in tools.yaml, which
# Toolbox uses to embed the search queries.
EMBEDDING_MODEL_NAME = "gemini-embedding-2"


def create_client() -> genai.Client:
    """Creates the client used to embed the datasets.

    Uses the Gemini API with the key in GOOGLE_API_KEY or GEMINI_API_KEY. To
    use Vertex AI instead, set GOOGLE_GENAI_USE_VERTEXAI=true together with
    GOOGLE_CLOUD_PROJECT and GOOGLE_CLOUD_LOCATION.
    """
    # Retry rate limit and server errors instead of failing the whole run.
    retry_options = types.HttpRetryOptions(attempts=5)
    return genai.Client(http_options=types.HttpOptions(retry_options=retry_options))


def embed_documents(client: genai.Client, texts: list[str]) -> list[list[float]]:
    """Embeds each text with `EMBEDDING_MODEL_NAME`.

    The text is embedded as is, without a task prefix, because that is how
    Toolbox embeds the search queries it compares these embeddings against.
    """
    embeddings: list[list[float]] = []
    for text in texts:
        response = client.models.embed_content(
            model=EMBEDDING_MODEL_NAME, contents=text
        )
        if not response.embeddings or response.embeddings[0].values is None:
            raise ValueError(f"No embedding returned for text: {text[:50]!r}")
        embeddings.append(response.embeddings[0].values)
    return embeddings


async def main() -> None:
    client = create_client()

    amenities: list[Amenity] = []
    with open("data/amenity_dataset.csv", "r") as f:
        reader = csv.DictReader(f, delimiter=",")
        for line in reader:
            amenity = Amenity.model_validate(line)
            if amenity.content:
                amenity.embedding = embed_documents(client, [amenity.content])[0]
                amenities.append(amenity)

    policies: list[Policy] = []
    with open("data/cymbalair_policy.csv", "r") as f:
        reader = csv.DictReader(f, delimiter=",")
        for line in reader:
            policy = Policy.model_validate(line)
            if policy.content:
                policy.embedding = embed_documents(client, [policy.content])[0]
                policies.append(policy)

    print("Completed embedding generation.")

    with open("data/amenity_dataset.csv.new", "w") as f:
        col_names = [
            "id",
            "name",
            "description",
            "location",
            "terminal",
            "category",
            "hour",
            "sunday_start_hour",
            "sunday_end_hour",
            "monday_start_hour",
            "monday_end_hour",
            "tuesday_start_hour",
            "tuesday_end_hour",
            "wednesday_start_hour",
            "wednesday_end_hour",
            "thursday_start_hour",
            "thursday_end_hour",
            "friday_start_hour",
            "friday_end_hour",
            "saturday_start_hour",
            "saturday_end_hour",
            "content",
            "embedding",
        ]
        writer = csv.DictWriter(f, col_names, delimiter=",")
        writer.writeheader()
        for amenity in amenities:
            writer.writerow(amenity.model_dump())

    with open("data/cymbalair_policy.csv.new", "w") as f:
        col_names = [
            "id",
            "content",
            "embedding",
        ]
        writer = csv.DictWriter(f, col_names, delimiter=",")
        writer.writeheader()
        for policy in policies:
            writer.writerow(policy.model_dump())

    print("Wrote data to CSV.")


if __name__ == "__main__":
    asyncio.run(main())
