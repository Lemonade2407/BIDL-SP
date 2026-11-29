# Airflow + spark-submit 客户端
# driver 以 client 模式运行在本容器，executor 在 spark-worker；
# 因此这里既需要 Java + Spark 客户端，也需要 Iceberg 运行期 jar。
FROM apache/airflow:2.9.3-python3.11

USER root
ARG SPARK_VERSION=3.5.3
ARG ICEBERG_VERSION=1.6.1
ENV SPARK_HOME=/opt/spark \
    JAVA_HOME=/usr/lib/jvm/java-17-openjdk-amd64 \
    PATH=/opt/spark/bin:/usr/local/bin:/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin

RUN set -eux; \
    apt-get update; \
    apt-get install -y --no-install-recommends openjdk-17-jre-headless curl procps; \
    rm -rf /var/lib/apt/lists/*; \
    curl -fsSL "https://archive.apache.org/dist/spark/spark-${SPARK_VERSION}/spark-${SPARK_VERSION}-bin-hadoop3.tgz" \
        | tar -xz -C /opt; \
    ln -s "/opt/spark-${SPARK_VERSION}-bin-hadoop3" /opt/spark; \
    cd /opt/spark/jars; \
    curl -fsSLO "https://repo1.maven.org/maven2/org/apache/iceberg/iceberg-spark-runtime-3.5_2.12/${ICEBERG_VERSION}/iceberg-spark-runtime-3.5_2.12-${ICEBERG_VERSION}.jar"; \
    curl -fsSLO "https://repo1.maven.org/maven2/org/apache/iceberg/iceberg-aws-bundle/${ICEBERG_VERSION}/iceberg-aws-bundle-${ICEBERG_VERSION}.jar"

USER airflow
RUN pip install --no-cache-dir "pandas>=2.2" "pyarrow>=15" "psycopg[binary]>=3.1" "sqlalchemy>=2.0"
