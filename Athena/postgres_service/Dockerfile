FROM ubuntu:24.04

RUN set -eux; \
    groupadd -g 70 -r postgres; \
    useradd -u 70 -r -g postgres -M -d /var/lib/postgresql -s /bin/sh postgres; \
    install -v -d -o postgres -g postgres -m 1777 /var/lib/postgresql

RUN set -eux; \
    apt-get update; \
    apt-get install -y \
        wget \
        unzip \
        build-essential \
        pkg-config \
        libicu-dev \
        libreadline-dev \
        libz-dev \
        bison \
        flex \
        gosu \
        locales

ENV LANG en_US.UTF-8
ENV LC_ALL en_US.UTF-8

RUN set -eux; \
    { printf 'en_US.UTF-8 UTF-8\n'; } > /etc/locale.gen; \
    { printf 'LANG=en_US.UTF-8\n'; } > /etc/locale.conf; \
    locale-gen

RUN mkdir /docker-entrypoint-initdb.d

ARG ATHENA_PG_COMMIT=a06410cb3bbeb41b5cdf75a5eba5bc786d170317
RUN set -eux; \
    wget -O postgresql.tar.gz "https://codeload.github.com/RoamLight/Athena_PG/tar.gz/${ATHENA_PG_COMMIT}"; \
    mkdir -p /usr/src/postgresql; \
    tar -xzf postgresql.tar.gz --strip-components=1 -C /usr/src/postgresql; \
    chmod +x /usr/src/postgresql/configure; \
    rm postgresql.tar.gz

RUN set -eux; \
	cd /usr/src/postgresql; \
	awk '$1 == "#define" && $2 == "DEFAULT_PGSOCKET_DIR" && $3 == "\"/tmp\"" { $3 = "\"/var/run/postgresql\""; print; next } { print }' src/include/pg_config_manual.h > src/include/pg_config_manual.h.new; \
	grep '/var/run/postgresql' src/include/pg_config_manual.h.new; \
	mv src/include/pg_config_manual.h.new src/include/pg_config_manual.h; \
    ./configure --prefix=/usr/local; \
    make -j "$(nproc)" install; \
    cd /usr/src/postgresql/contrib/pg_prewarm; \
    make install; \
    postgres --version

RUN set -eux; \
    wget -O REL16_1_6_1.tar.gz "https://github.com/ossc-db/pg_hint_plan/archive/refs/tags/REL16_1_6_1.tar.gz"; \
    tar -xf REL16_1_6_1.tar.gz -C /usr/src; \
    cd /usr/src/pg_hint_plan-REL16_1_6_1; \
    make install

RUN set -eux; \
    cp -v /usr/local/share/postgresql/postgresql.conf.sample /usr/local/share/postgresql/postgresql.conf.sample.orig; \
    sed -ri "s!^#?(listen_addresses)\s*=\s*\S+.*!\1 = '*'!" /usr/local/share/postgresql/postgresql.conf.sample; \
    grep -F "listen_addresses = '*'" /usr/local/share/postgresql/postgresql.conf.sample

COPY postgresql.conf /
RUN set -eux; \
    cat /postgresql.conf >> /usr/local/share/postgresql/postgresql.conf.sample; \
    printf "\nshared_preload_libraries = 'pg_hint_plan,pg_prewarm'\n" >> /usr/local/share/postgresql/postgresql.conf.sample

RUN install -v -d -o postgres -g postgres -m 3777 /var/run/postgresql

RUN install -d -o postgres -g postgres -m 0755 /var/lib/athena-plans \
    && install -o postgres -g postgres -m 0644 /dev/null /var/lib/athena-plans/Athena_join_order_plans.txt \
    && ln -s /var/lib/athena-plans/Athena_join_order_plans.txt /tmp/Athena_join_order_plans.txt

ENV PGDATA /var/lib/postgresql/data
RUN install -v -d -o postgres -g postgres -m 1777 "$PGDATA"
VOLUME /var/lib/postgresql/data

COPY --chmod=755 docker-entrypoint.sh docker-ensure-initdb.sh /usr/local/bin/
RUN ln -sT docker-ensure-initdb.sh /usr/local/bin/docker-enforce-initdb.sh
ENTRYPOINT ["docker-entrypoint.sh"]

STOPSIGNAL SIGINT

EXPOSE 5432
CMD ["postgres"]
