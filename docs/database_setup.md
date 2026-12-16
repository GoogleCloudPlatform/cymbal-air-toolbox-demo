# Database Setup Guide

This guide provides detailed instructions for setting up and configuring the
supported databases for Cymbal Air. This setup is required to populate the
database with the necessary data for the application to use.

> [!NOTE]
> This setup is only compatible with tools that support the `execute-sql`
> command. If you have already set up your own databases and they are populated
> with the required data, you may skip this step.

## Setup Instructions

Follow the steps below for the database of your choice:

### **1. Create Your Database Instance**

First, you need to create an instance of your chosen database. For detailed
instructions, select the appropriate guide below. If you already have an
instance, you can proceed to the next step.

* **[AlloyDB for PostgreSQL](https://cloud.google.com/alloydb/docs/quickstart)**
* **[Cloud SQL for PostgreSQL](https://cloud.google.com/sql/docs/postgres/quickstart)**
* **[Cloud SQL for MySQL](https://cloud.google.com/sql/docs/mysql/quickstart)**
* **[Cloud SQL for SQL Server](https://cloud.google.com/sql/docs/sqlserver/quickstart)**
* **[BigQuery](https://cloud.google.com/bigquery/docs/quickstarts/load-data-console)**
* **[Spanner](https://cloud.google.com/spanner/docs/quickstart-console)**
* **[PostgreSQL](https://www.postgresql.org/download/)**


### **2. Configure Environment Variables**

Next, configure the necessary environment variables in your terminal. These
variables are used by the MCP Toolbox to connect to your database for the
initial data load.

<details>
<summary><b>AlloyDB for PostgreSQL</b></summary>

```bash
export ALLOYDB_POSTGRES_PROJECT="<PROJECT_ID>"
export ALLOYDB_POSTGRES_REGION="<REGION>"
export ALLOYDB_POSTGRES_CLUSTER="<CLUSTER_NAME>"
export ALLOYDB_POSTGRES_INSTANCE="<INSTANCE_NAME>"
export ALLOYDB_POSTGRES_DATABASE="<DATABASE_NAME>"
export ALLOYDB_POSTGRES_USER="<USERNAME>"
export ALLOYDB_POSTGRES_PASSWORD="<PASSWORD>"
```
</details>
<details>
<summary><b>Cloud SQL for PostgreSQL</b></summary>

```bash
export CLOUD_SQL_POSTGRES_PROJECT="<PROJECT_ID>"
export CLOUD_SQL_POSTGRES_REGION="<REGION>"
export CLOUD_SQL_POSTGRES_INSTANCE="<INSTANCE_ID>"
export CLOUD_SQL_POSTGRES_DATABASE="<DATABASE_NAME>"
export CLOUD_SQL_POSTGRES_USER="<USER_ID>"
export CLOUD_SQL_POSTGRES_PASSWORD="<PASSWORD>"
```
</details>
<details>
<summary><b>Cloud SQL for MySQL</b></summary>

```bash
export CLOUD_SQL_MYSQL_PROJECT="<PROJECT_ID>"
export CLOUD_SQL_MYSQL_REGION="<REGION>"
export CLOUD_SQL_MYSQL_INSTANCE="<INSTANCE_ID>"
export CLOUD_SQL_MYSQL_DATABASE="<DATABASE_NAME>"
export CLOUD_SQL_MYSQL_USER="<USER_ID>"
export CLOUD_SQL_MYSQL_PASSWORD="<PASSWORD>"
```
</details>
<details>
<summary><b>Cloud SQL for SQL Server</b></summary>

```bash
export CLOUD_SQL_MSSQL_PROJECT="<PROJECT_ID>"
export CLOUD_SQL_MSSQL_REGION="<REGION>"
export CLOUD_SQL_MSSQL_INSTANCE="<INSTANCE_ID>"
export CLOUD_SQL_MSSQL_DATABASE="<DATABASE_NAME>"
export CLOUD_SQL_MSSQL_IP_ADDRESS="<IP_ADDRESS>"
export CLOUD_SQL_MSSQL_USER="<USER_ID>"
export CLOUD_SQL_MSSQL_PASSWORD="<PASSWORD>"
```
</details>
<details>
<summary><b>BigQuery</b></summary>

```bash
export BIGQUERY_PROJECT="<PROJECT_ID>"
```
</details>
<details>
<summary><b>Spanner</b></summary>

```bash
export SPANNER_PROJECT="<PROJECT_ID>"
export SPANNER_INSTANCE="<INSTANCE_NAME>"
export SPANNER_DATABASE="<DATABASE_NAME>"
```
</details>
<details>
<summary><b>PostgreSQL</b></summary>

```bash
export POSTGRES_HOST="<HOST>"
export POSTGRES_PORT="<PORT>"
export POSTGRES_DATABASE="<DATABASE_NAME>"
export POSTGRES_USER="<USERNAME>"
export POSTGRES_PASSWORD="<PASSWORD>"
```
</details>

### **3. Run Toolbox for Data Initialization**

With the environment variables set, run the MCP Toolbox with the `--prebuilt`
flag corresponding to your chosen database. This will start a temporary server
to allow for data initialization. The `--enable-api` flag turns on the Toolbox
`/api` endpoint, which the initialization script uses.

* **For AlloyDB for Postgres:**
  ```bash
  ./toolbox --prebuilt alloydb-postgres --enable-api
  ```

* **For CloudSQL for Posgres:**
  ```bash
  ./toolbox --prebuilt cloud-sql-postgres --enable-api
  ```

* **For Cloud SQL for MySQL:**
  ```bash
  ./toolbox --prebuilt cloud-sql-mysql --enable-api
  ```

* **For Cloud SQL for SQL Server:**
  ```bash
  ./toolbox --prebuilt cloud-sql-mssql --enable-api
  ```

* **For BigQuery:**
  ```bash
  ./toolbox --prebuilt bigquery --enable-api
  ```

* **For Spanner:**
  ```bash
  ./toolbox --prebuilt spanner --enable-api
  ```

* **For PostgreSQL:**
  ```bash
  ./toolbox --prebuilt postgres --enable-api
  ```

### 4. Install the Dependencies

Install the dependencies using `pip`. You may wish to do this in a virtual
environment, e.g. [venv](https://docs.python.org/3/library/venv.html):

```bash
pip install -r requirements.txt
```

### **5. Initialize the Database**

While Toolbox is running, open a new terminal and execute the database
initialization script. This will populate your database with the Cymbal Air
data.

```bash
python -m data.run_database_init
```

> [!TIP]
> You can also run `data/run_database_export.py` to export all data from your
> database to CSV.

### **6. Create the Final Toolbox Configuration**

Once the database is initialized, stop the temporary Toolbox server (with
`Cmd+C` or `Ctrl+C`). Now, create a `tools.yaml` file to define the data
sources, authentication, embedding model, and tools for the agentic app.

Your `tools.yaml` file must contain the following sections:

* **A `sources` section**

    Configure this section with a data source named `my-pg-instance` according to
    the **[official guide on configuring data
    sources](https://mcp-toolbox.dev/documentation/configuration/#sources)**.

* **[Optional] An `authServices` section**

    Only required if you want to enable ticket-related features like booking or
    viewing a user's ticket history. To set it up, add a service named
    `my_google_service` by following the **[`authServices` configuration
    guide](https://mcp-toolbox.dev/documentation/configuration/authentication/)**.

* **An `embeddingModels` section**

    Required by the `search_amenities` and `search_policies` tools, which use it
    to embed the search query before it is sent to the database. Add a model
    named `gemini_embedding` that uses the same model as the embeddings stored
    in the database (`EMBEDDING_MODEL_NAME` in
    [`data/run_generate_embeddings.py`](../data/run_generate_embeddings.py)):

    ```yaml
    embeddingModels:
      gemini_embedding:
        kind: gemini
        model: gemini-embedding-2
        project: <PROJECT_ID>
        location: global
    ```

    With `project` and `location` set, Toolbox calls the model through Vertex
    AI with Application Default Credentials, so the account that runs Toolbox
    needs the Vertex AI User role (`roles/aiplatform.user`). To use a Gemini API
    key instead, replace those two fields with `apiKey` and make sure
    `GOOGLE_CLOUD_PROJECT` and `GOOGLE_CLOUD_LOCATION` are not both set where
    Toolbox runs, otherwise Vertex AI is still used. Do not set `dimension`:
    the database stores the model's default 3072-dimension embeddings. See the
    **[Gemini embedding model
    guide](https://mcp-toolbox.dev/documentation/configuration/embedding-models/gemini/)**
    for details.

    Embeddings from different models are not comparable. If your database was
    initialized with embeddings from another model, the search tools return no
    results until you initialize it again (step 5), which recreates all
    tables, including `tickets`.

* **The `tools` and `toolsets` sections**

    You don't need to write these from scratch. Simply copy the `tools` and
    `toolsets` sections directly from the [`tools.yaml`](../tools.yaml) file located
    in the root of this repository and paste them into your new configuration file.

> [!TIP]
> You will need to **[create a Client
> ID](https://support.google.com/cloud/answer/6158849)** for your app.

### **7. Launch the Toolbox**

Finally, restart the Toolbox with your new `tools.yaml` config:

```bash
./toolbox --tools-file=PATH/TO/YOUR/tools.yaml --enable-api
```

With these steps, your database is now set up and ready to be used with Cymbal
Air.
