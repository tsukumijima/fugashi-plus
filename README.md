# fugashi-plus

[![Current PyPI packages](https://badge.fury.io/py/fugashi-plus.svg)](https://pypi.org/project/fugashi-plus/)
![Test Status](https://github.com/tsukumijima/fugashi-plus/workflows/test-manylinux/badge.svg)
[![PyPI - Downloads](https://img.shields.io/pypi/dm/fugashi-plus)](https://pypi.org/project/fugashi-plus/)
![Supported Platforms](https://img.shields.io/badge/platforms-linux%20macosx%20windows-blue)

fugashi-plus は、主に Windows 対応や MeCab の [shogo82148/mecab](https://github.com/shogo82148/mecab) 派生フォークへの移行、free-threaded Python 対応、UniDic ダウンローダー内蔵など、コードのメンテナンスと機能強化を目的とした、[fugashi](https://github.com/polm/fugashi) の派生ライブラリです。

## Changes in this fork

- **パッケージ名を `fugashi-plus` に変更**
  - ライブラリ名は `fugashi` から変更されておらず、[fugashi](https://github.com/polm/fugashi) 本家同様に `import fugashi` でインポートできる
  - [fugashi](https://github.com/polm/fugashi) 本家のドロップイン代替として利用できる
- **Cython モジュールに型ヒント (Type Hints) を追加**
  - fugashi 本家には型ヒントが同梱されておらず、また fugashi はほぼ 100% Cython で書かれているため、Pylance などでのコード補完や型チェックが全く効かない
  - fugashi-plus では Cython モジュールに型ヒントを追加したことで、コード補完や型チェックが効くようになっている
- **MeCab を継続メンテナンスされている [shogo82148/mecab](https://github.com/shogo82148/mecab) 系 ([tsukumijima/mecab](https://github.com/tsukumijima/mecab)) に移行**
  - **オリジナルの MeCab ([taku910/mecab](https://github.com/taku910/mecab)) は、2020年以降メンテナンスが停止している**
    - fugashi 本家では Windows 向け wheel のみ [chezou/mecab](https://github.com/chezou/mecab) が使われているが、2018年以降更新されていない
    - 以前の fugashi-plus で利用していた [ikegami-yukino/mecab](https://github.com/ikegami-yukino/mecab) もアーカイブされ、後継として [shogo82148/mecab](https://github.com/shogo82148/mecab) が案内されている
  - **[shogo82148/mecab](https://github.com/shogo82148/mecab) は C++17 以降と最新の Visual Studio (Build Tools v143 以降) に対応しており、Windows 64bit でも VS2019 に固定せずにビルドできる**
  - **UniDic 2.3.0 以降 (3.1.0 を含む) でユーザー辞書のビルドに失敗する問題を根本修正**
    - 参考資料:
      - https://github.com/taku910/mecab/issues/10
      - https://github.com/taku910/mecab/pull/70
      - https://github.com/polm/fugashi/issues/75
    - 調査の結果、原因は UniDic 側の不備ではなく、MeCab の辞書コンパイラ (`mecab/src/dictionary.cpp`) にある2つの検証処理の誤りだった
      1. 接続行列の第1次元は前の単語の右接続 ID 上限 (`matrix.left_size()`)、第2次元は次の単語の左接続 ID 上限 (`matrix.right_size()`) である。それにもかかわらず `dictionary.cpp` が左右を逆に比較していたため、非正方行列の UniDic 2.3.0 以降で失敗していた
      2. `ContextID::left_size()` と `right_size()` が返すのは ID の種類数ではなく素性キー行数である。等価な複数素性で同一 ID を共有して行列を圧縮する UniDic 3.1.0 では、左右を入れ替えただけの [taku910/mecab#70](https://github.com/taku910/mecab/pull/70) や `ikegami-yukino/mecab` でも失敗していた
    - [tsukumijima/mecab](https://github.com/tsukumijima/mecab) では2箇所の検証を、`left_ids()` は `[0, matrix.right_size())` の範囲、`right_ids()` は `[0, matrix.left_size())` の範囲に収まるかを確認する値域検査へ修正している。上流の shogo82148/mecab へ取り込まれるまで、fugashi-plus の各 OS wheel は tsukumijima/mecab を使用してビルドしている
    - これにより、UniDic 2.1.2・2.3.0・3.1.0・3.1.1・202302・202512 のいずれでも、辞書バイナリを加工せずにユーザー辞書をビルドできる
- **国語研 (NINJAL) 公式 UniDic (2.1.2〜202512, CWJ / CSJ) のダウンローダー API および CLI を内蔵**
  - `unidic` パッケージ付属の `python -m unidic download` は UniDic 3.1.0 で更新が停止しており、最新版の取得や、プログラムからの冪等な導入を保証する用途には利用しづらい
  - 2.1.2〜202512 の CWJ (現代書き言葉) と CSJ (日本語話し言葉) に加え、unidic-py のパッチ適用済み 2.3.0 (`cwj-2.3.0+2020-10-08`) とテスト用ダミー辞書 (`blank`) を取得できる
  - cotonoha の S3 ミラーで配布されている `cwj-3.1.0` (`3.1.0+2021-08-31`) と `cwj-2.3.0+2020-10-08` はミラーから取得し、国語研サーバーへの負荷を抑えている
  - Python API (`fugashi.download_unidic()`) と CLI (`fugashi-download-unidic`) の両方を備える
  - `fugashi.download_unidic()` は指定バージョンが配置済みならネットワーク接続せず即座に辞書ディレクトリの `Path` を返すため、起動時や任意のタイミングで呼び出して導入済みであることを保証できる
  - フル版の Deflate64 圧縮アーカイブでも、標準 `zipfile` へモンキーパッチを当てずに `inflate64` でストリーム展開しつつ CRC32 を検証する。途中切断時の `Range` レジュームや指数バックオフリトライ、一時ディレクトリを用いた差し替えにも対応する
- **Windows 環境において、システム辞書・ユーザー辞書の保存先パス指定が正常に機能しない問題を修正**
  - fugashi 本家では `GenericTagger` クラス・`build_dictionary()` の両方で MeCab に渡す引数の分割に `shlex.split()` が使われていたが、shlex は Windows パスを正しく解釈しない
  - fugashi-plus では、Windows のみ shlex を使わず独自に引数解析を行うことで、ライブラリユーザー側でワークアラウンドを挟むことなく、正常にシステム辞書・ユーザー辞書の保存先パスを指定できるようにしている
- **`Tagger` クラスのコンストラクタで、`unidic` / `unidic-lite` パッケージのインストール有無に関わらず、引数に指定されたシステム辞書を利用するよう変更**
  - fugashi 本家では `unidic` / `unidic-lite` パッケージがインストール済みの環境だと、`Tagger` クラスのコンストラクタ引数 (`arg`) に独自にシステム辞書のパスを指定しても、常に `unidic` / `unidic-lite` パッケージ内蔵の UniDic が優先して利用されてしまっていた
  - fugashi-plus では、コンストラクタ引数 (`arg`) の文字列内に `-r` や `-d` オプションが含まれない場合にのみ、`unidic` / `unidic-lite` パッケージに内蔵の UniDic を検出するロジックに変更している
- **Python 3.14t / 3.15t の free-threaded (nogil) ビルドおよび Python 3.15 に対応**
  - Cython モジュール (`fugashi/fugashi.pyx`) に `freethreading_compatible=True` を指定しており、free-threaded ビルドの Python 環境でインポートしても GIL が再有効化されない
  - 通常版 (Python 3.9〜3.15) に加え、Python 3.14t / 3.15t 用のビルド済み wheel も Linux・macOS・Windows 向けに配布している
  - MeCab の `Tagger` インスタンス自体はスレッドセーフではないため、マルチスレッド環境ではスレッドごとに独立した `Tagger` インスタンスを作成して利用する前提としている
- **その他コードのクリーンアップなど**

## Installation

下記コマンドを実行して、ライブラリをインストールできます。

```bash
pip install fugashi-plus

# UniDic (2.1.2〜202512, CWJ / CSJ) のダウンローダーと unidic パッケージをまとめて導入する場合
pip install 'fugashi-plus[unidic]'

# 軽量な UniDic 2.1.2 (unidic-lite) を使う場合
pip install 'fugashi-plus[unidic-lite]'
```

### UniDic のダウンロード (CLI / Python API)

`fugashi-plus[unidic]` を導入した環境では、CLI または Python API から最新の UniDic を取得できます。

```bash
# 最新版 (cwj-202512) を unidic パッケージの dicdir へダウンロード
fugashi-download-unidic

# フル版や CSJ (話し言葉) を指定してダウンロード
fugashi-download-unidic --version latest-full
fugashi-download-unidic --corpus csj --version latest

# 利用可能なバージョン一覧を表示
fugashi-download-unidic --list
```

```python
import fugashi

# 未導入のときだけ最新版 (cwj-202512) をダウンロードし、すでに導入済みなら即座に Path を返す
dicdir = fugashi.download_unidic()

# 任意のバージョン・コーパス・エディションを指定する例
dicdir_full = fugashi.download_unidic("latest", corpus="cwj", edition="full")
```

下記のドキュメントは、[fugashi](https://github.com/polm/fugashi) 本家のドキュメントを改変なしでそのまま引き継いでいます。  
これらのドキュメントの内容が fugashi-plus にも通用するかは保証されません。

-------

[![Open in Streamlit](https://static.streamlit.io/badges/streamlit_badge_black_white.svg)](https://fugashi.streamlit.app)
[![Current PyPI packages](https://badge.fury.io/py/fugashi.svg)](https://pypi.org/project/fugashi/)
![Test Status](https://github.com/polm/fugashi/workflows/test-manylinux/badge.svg)
[![PyPI - Downloads](https://img.shields.io/pypi/dm/fugashi)](https://pypi.org/project/fugashi/)
![Supported Platforms](https://img.shields.io/badge/platforms-linux%20macosx%20windows-blue)

# fugashi

<img src="https://github.com/polm/fugashi/raw/main/fugashi.png" width=125 height=125 alt="fugashi by Irasutoya" />

fugashi is a Cython wrapper for [MeCab](https://taku910.github.io/mecab/), a
Japanese tokenizer and morphological analysis tool.  Wheels are provided for
Linux, OSX (Intel), and Win64, and UniDic is [easy to install](#installing-a-dictionary).

**issueを英語で書く必要はありません。**

Check out the [interactive demo][], see the [blog post](https://www.dampfkraft.com/nlp/fugashi.html) for background
on why fugashi exists and some of the design decisions, or see [this
guide][guide] for a basic introduction to Japanese tokenization.

[guide]: https://www.dampfkraft.com/nlp/how-to-tokenize-japanese.html
[interactive demo]: https://fugashi.streamlit.app

If you are on a platform for which wheels are not provided, you'll need to
install MeCab first. It's recommended you install [from
source](https://github.com/taku910/mecab). If you need to build from source on
Windows, [@chezou's fork](https://github.com/chezou/mecab) is recommended; see
[issue #44](https://github.com/polm/fugashi/issues/44#issuecomment-954426115)
for an explanation of the problems with the official repo.

Known platforms without wheels:

- musl-based distros like alpine [#77](https://github.com/polm/fugashi/issues/77)
- PowerPC
- Windows 32bit

## Usage

```python
from fugashi import Tagger

tagger = Tagger('-Owakati')
text = "麩菓子は、麩を主材料とした日本の菓子。"
tagger.parse(text)
# => '麩 菓子 は 、 麩 を 主材 料 と し た 日本 の 菓子 。'
for word in tagger(text):
    print(word, word.feature.lemma, word.pos, sep='\t')
    # "feature" is the Unidic feature data as a named tuple
```

## Installing a Dictionary

fugashi requires a dictionary. [UniDic](https://unidic.ninjal.ac.jp/) is
recommended, and two easy-to-install versions are provided.

  - [unidic-lite](https://github.com/polm/unidic-lite), a slightly modified version 2.1.2 of Unidic (from 2013) that's relatively small
  - [unidic](https://github.com/polm/unidic-py), the latest UniDic 3.1.0, which is 770MB on disk and requires a separate download step

If you just want to make sure things work you can start with `unidic-lite`, but
for more serious processing `unidic` is recommended. For production use you'll
generally want to generate your own dictionary too; for details see the [MeCab
documentation](https://taku910.github.io/mecab/learn.html).

To get either of these dictionaries, you can install them directly using `pip`
or do the below:

```sh
pip install 'fugashi[unidic-lite]'

# The full version of UniDic requires a separate download step
pip install 'fugashi[unidic]'
python -m unidic download
```

For more information on the different MeCab dictionaries available, see [this article](https://www.dampfkraft.com/nlp/japanese-tokenizer-dictionaries.html).

## Dictionary Use

fugashi is written with the assumption you'll use Unidic to process Japanese,
but it supports arbitrary dictionaries. 

If you're using a dictionary besides Unidic you can use the GenericTagger like this:

```python
from fugashi import GenericTagger
tagger = GenericTagger()

# parse can be used as normal
tagger.parse('something')
# features from the dictionary can be accessed by field numbers
for word in tagger(text):
    print(word.surface, word.feature[0])
```

You can also create a dictionary wrapper to get feature information as a named tuple. 

```python
from fugashi import GenericTagger, create_feature_wrapper
CustomFeatures = create_feature_wrapper('CustomFeatures', 'alpha beta gamma')
tagger = GenericTagger(wrapper=CustomFeatures)
for word in tagger.parseToNodeList(text):
    print(word.surface, word.feature.alpha)
```

## Citation

If you use fugashi in research, it would be appreciated if you cite this paper. You can read it at [the ACL Anthology](https://www.aclweb.org/anthology/2020.nlposs-1.7/) or [on Arxiv](https://arxiv.org/abs/2010.06858).

    @inproceedings{mccann-2020-fugashi,
        title = "fugashi, a Tool for Tokenizing {J}apanese in Python",
        author = "McCann, Paul",
        booktitle = "Proceedings of Second Workshop for NLP Open Source Software (NLP-OSS)",
        month = nov,
        year = "2020",
        address = "Online",
        publisher = "Association for Computational Linguistics",
        url = "https://www.aclweb.org/anthology/2020.nlposs-1.7",
        pages = "44--51",
        abstract = "Recent years have seen an increase in the number of large-scale multilingual NLP projects. However, even in such projects, languages with special processing requirements are often excluded. One such language is Japanese. Japanese is written without spaces, tokenization is non-trivial, and while high quality open source tokenizers exist they can be hard to use and lack English documentation. This paper introduces fugashi, a MeCab wrapper for Python, and gives an introduction to tokenizing Japanese.",
    }

## Alternatives

If you have a problem with fugashi feel free to open an issue. However, there
are some cases where it might be better to use a different library.

- If you don't want to deal with installing MeCab at all, try [SudachiPy](https://github.com/WorksApplications/sudachi.rs).
- If you need to work with Korean, try [pymecab-ko](https://github.com/NoUnique/pymecab-ko) or [KoNLPy](https://konlpy.org/en/latest/).

## License and Copyright Notice

fugashi is released under the terms of the [MIT license](./LICENSE). Please
copy it far and wide.

fugashi is a wrapper for MeCab, and fugashi wheels include MeCab binaries.
MeCab is copyrighted free software by Taku Kudo `<taku@chasen.org>` and Nippon
Telegraph and Telephone Corporation, and is redistributed under the [BSD
License](./LICENSE.mecab).
