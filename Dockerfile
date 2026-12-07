FROM quay.io/pypa/manylinux2014_x86_64

RUN yum install -y gettext-devel && \
    git clone --depth=1 --branch main https://github.com/tsukumijima/mecab.git && \
    cd mecab/mecab && \
    ./autogen.sh && \
    ./configure --enable-utf8-only && \
    make -j"$(nproc)" && \
    make install
