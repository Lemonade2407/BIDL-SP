# Spark 运行镜像（Plan B：不依赖 Docker Hub 的 apache/spark）
# 背景：本网络下 apache/spark:3.5.3 拉取吞吐约 0.36 MB/s，改用本地已有的
# bidlsp-api（python:3.11-slim / Debian glibc）作为基础，安装 JRE 17 + PySpark。
# PySpark wheel 自带 Spark 发行版的 jars 与 bin 脚本，等价于一份 Spark 3.5.3 安装。
FROM bidlsp-api:latest

USER root
ARG PYSPARK_VERSION=3.5.3
ARG ICEBERG_VERSION=1.6.1
ENV SPARK_HOME=/opt/spark

RUN set -eux; \
    apt-get update; \
    apt-get install -y --no-install-recommends openjdk-21-jre-headless curl ca-certificates; \
    rm -rf /var/lib/apt/lists/*; \
    pip install --no-cache-dir -i https://pypi.tuna.tsinghua.edu.cn/simple \
        "pyspark==${PYSPARK_VERSION}" "pandas>=2.2" "pyarrow>=15" "psycopg[binary]>=3.1" "sqlalchemy>=2.0"; \
    ln -sfn "$(python3 -c 'import os, pyspark; print(os.path.dirname(pyspark.__file__))')" "$SPARK_HOME"; \
    cd "$SPARK_HOME/jars"; \
    curl -fsSLO "https://repo1.maven.org/maven2/org/apache/iceberg/iceberg-spark-runtime-3.5_2.12/${ICEBERG_VERSION}/iceberg-spark-runtime-3.5_2.12-${ICEBERG_VERSION}.jar"; \
    ls -lh iceberg-*.jar; \
    java -version

# 构建期冒烟：JDK 21 下必须能真正拉起一个本地 Spark 作业，否则在构建阶段直接失败。
RUN SPARK_LOCAL_IP=127.0.0.1 python3 -c "from pyspark.sql import SparkSession; s = SparkSession.builder.master('local[1]').config('spark.ui.enabled', 'false').getOrCreate(); assert s.range(3).count() == 3; s.stop(); print('spark smoke ok')"

ENV PATH=$SPARK_HOME/bin:$SPARK_HOME/sbin:$PATH
