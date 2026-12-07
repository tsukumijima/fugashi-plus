"""Regression tests for MeCab context ID range validation during dictionary builds."""

from __future__ import annotations

import subprocess
import sys
from pathlib import Path

from fugashi import GenericTagger, build_dictionary


def _write_non_square_system_dictionary(
    dic_dir: Path,
    left_id_def: str,
    right_id_def: str,
) -> None:
    """Create and compile a minimal non-square system dictionary (R=4, L=2)."""
    dic_dir.mkdir(parents=True, exist_ok=True)
    (dic_dir / "dicrc").write_text(
        "cost-factor = 800\n"
        "bos-feature = BOS/EOS\n"
        "output-format-type = simple\n"
        "node-format-simple = %m\\t%H\\n\n"
        "unk-format-simple = %m\\t%H\\n\n"
        "eos-format-simple = EOS\\n\n",
        encoding="utf-8",
    )
    (dic_dir / "char.def").write_text(
        "DEFAULT 1 0 0\n"
        "SPACE   0 1 0\n"
        "0x0020 SPACE\n",
        encoding="utf-8",
    )
    (dic_dir / "unk.def").write_text(
        "DEFAULT,0,0,8000,UNK\n"
        "SPACE,0,0,8000,SPACE\n",
        encoding="utf-8",
    )
    (dic_dir / "rewrite.def").write_text(
        "[unigram rewrite]\n"
        "*  $1\n\n"
        "[left rewrite]\n"
        "*  $1\n\n"
        "[right rewrite]\n"
        "*  $1\n",
        encoding="utf-8",
    )
    # matrix.def header: R=4 (rcAttr in [0, 4)), L=2 (lcAttr in [0, 2))
    (dic_dir / "matrix.def").write_text(
        "4 2\n"
        "0 0 0\n"
        "0 1 10\n"
        "1 0 20\n"
        "1 1 30\n"
        "2 0 40\n"
        "2 1 50\n"
        "3 0 60\n"
        "3 1 70\n",
        encoding="utf-8",
    )
    (dic_dir / "dic.csv").write_text(
        "alpha,1,2,100,A\n"
        "beta,1,3,200,B\n",
        encoding="utf-8",
    )
    (dic_dir / "left-id.def").write_text(left_id_def, encoding="utf-8")
    (dic_dir / "right-id.def").write_text(right_id_def, encoding="utf-8")

    build_dictionary(f'mecab-dict-index -d "{dic_dir}" -o "{dic_dir}" -f utf8 -t utf8')


def test_build_user_dict_non_square_matrix(tmp_path: Path) -> None:
    dic_dir = tmp_path / "sys_nonsquare"
    _write_non_square_system_dictionary(
        dic_dir,
        left_id_def="0 BOS/EOS\n1 A\n",
        right_id_def="0 BOS/EOS\n1 R1\n2 A\n3 B\n",
    )

    auto_csv = tmp_path / "user_auto.csv"
    auto_csv.write_text("gamma,-1,-1,150,A\n", encoding="utf-8")
    explicit_csv = tmp_path / "user_explicit.csv"
    explicit_csv.write_text("gamma,1,2,150,A\n", encoding="utf-8")

    auto_dic = tmp_path / "user_auto.dic"
    explicit_dic = tmp_path / "user_explicit.dic"

    build_dictionary(
        f'mecab-dict-index -d "{dic_dir}" -u "{auto_dic}" -f utf8 -t utf8 "{auto_csv}"'
    )
    build_dictionary(
        f'mecab-dict-index -d "{dic_dir}" -u "{explicit_dic}" -f utf8 -t utf8 "{explicit_csv}"'
    )

    assert auto_dic.read_bytes() == explicit_dic.read_bytes()

    dummy_rc = tmp_path / "mecabrc"
    dummy_rc.write_text("", encoding="utf-8")
    tagger = GenericTagger(f'-r "{dummy_rc}" -d "{dic_dir}" -u "{auto_dic}"')
    nodes = tagger("gamma")
    assert [n.surface for n in nodes] == ["gamma"]
    assert nodes[0].feature_raw == "A"


def test_build_user_dict_shared_context_ids(tmp_path: Path) -> None:
    """UniDic 3.1.0 shares IDs across multiple context features."""
    dic_dir = tmp_path / "sys_shared"
    _write_non_square_system_dictionary(
        dic_dir,
        left_id_def="0 BOS/EOS\n1 A\n1 B\n",
        right_id_def="0 BOS/EOS\n1 R1\n2 A\n3 B\n3 C\n",
    )

    auto_csv = tmp_path / "user_auto.csv"
    auto_csv.write_text("delta,-1,-1,120,B\n", encoding="utf-8")
    explicit_csv = tmp_path / "user_explicit.csv"
    explicit_csv.write_text("delta,1,3,120,B\n", encoding="utf-8")

    auto_dic = tmp_path / "user_auto.dic"
    explicit_dic = tmp_path / "user_explicit.dic"

    build_dictionary(
        f'mecab-dict-index -d "{dic_dir}" -u "{auto_dic}" -f utf8 -t utf8 "{auto_csv}"'
    )
    build_dictionary(
        f'mecab-dict-index -d "{dic_dir}" -u "{explicit_dic}" -f utf8 -t utf8 "{explicit_csv}"'
    )

    assert auto_dic.read_bytes() == explicit_dic.read_bytes()

    dummy_rc = tmp_path / "mecabrc"
    dummy_rc.write_text("", encoding="utf-8")
    tagger = GenericTagger(f'-r "{dummy_rc}" -d "{dic_dir}" -u "{auto_dic}"')
    nodes = tagger("delta")
    assert [n.surface for n in nodes] == ["delta"]
    assert nodes[0].feature_raw == "B"


def test_build_user_dict_rejects_out_of_range_context_id(tmp_path: Path) -> None:
    dic_dir = tmp_path / "sys_bad"
    _write_non_square_system_dictionary(
        dic_dir,
        left_id_def="0 BOS/EOS\n2 A\n",
        right_id_def="0 BOS/EOS\n1 R1\n2 A\n3 B\n",
    )

    bad_csv = tmp_path / "user_bad.csv"
    bad_csv.write_text("gamma,-1,-1,150,A\n", encoding="utf-8")
    bad_dic = tmp_path / "user_bad.dic"

    # MeCab's CHECK_DIE exits the process on fatal dictionary compiler errors,
    # so run the negative case in an isolated child process. Pass the MeCab
    # argument string via sys.argv so Windows backslashes are never interpreted
    # as Python string escapes.
    mecab_args = f'mecab-dict-index -d "{dic_dir}" -u "{bad_dic}" -f utf8 -t utf8 "{bad_csv}"'
    proc = subprocess.run(
        [
            sys.executable,
            "-c",
            "import sys; from fugashi import build_dictionary; build_dictionary(sys.argv[1])",
            mecab_args,
        ],
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode != 0
    assert not bad_dic.exists()
    assert "Traceback" not in proc.stderr
