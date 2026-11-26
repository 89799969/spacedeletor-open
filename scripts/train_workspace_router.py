"""Train advice routing from independently verified directory-level labels."""
import argparse
import json
import hashlib
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from app.workspace.triage import FEATURES, features
from scripts.dataset_groups import normalize_groups


def train(records, output):
    records = [r for r in records if r.get("expected") in {"RETAIN", "REVIEW"}]
    if len(records) < 30 or any(r.get("human_verified") is not True for r in records):
        raise ValueError("至少需要 30 条人工核验的目录级 RETAIN/REVIEW 标签；旧版文件标签不能直接使用")
    ids = [r.get('case_id') for r in records]
    if any(not isinstance(value, str) or not value for value in ids) or len(ids) != len(set(ids)):
        raise ValueError('训练 case_id 必须存在且不重复；重复采集不能代替独立样本')
    if any(not isinstance(r.get('group'), str) or not r['group'] for r in records):
        raise ValueError('训练数据需要明确的独立工作区分组')
    if any(r.get('group_verified') is not True for r in records):
        raise ValueError('项目来源分组尚未人工核验；同源副本不能作为独立分组')
    records = normalize_groups(records)
    if len({r['group'] for r in records}) < 6:
        raise ValueError("至少需要 6 个独立项目或应用分组")
    import lightgbm as lgb
    import numpy as np
    from sklearn.linear_model import LogisticRegression
    from sklearn.model_selection import GroupShuffleSplit
    from sklearn.metrics import accuracy_score, recall_score
    groups = np.array([r["group"] for r in records])
    X = np.array([features(r["candidate"]) for r in records], dtype=float)
    y = np.array([r["expected"] == "REVIEW" for r in records], dtype=int)
    train_cal, test_idx = next(GroupShuffleSplit(n_splits=1, test_size=.2, random_state=42).split(X, y, groups))
    train_rel, cal_rel = next(GroupShuffleSplit(n_splits=1, test_size=.25, random_state=43).split(X[train_cal], y[train_cal], groups[train_cal]))
    train_idx, cal_idx = train_cal[train_rel], train_cal[cal_rel]
    if any(len(set(y[index])) != 2 for index in (train_idx, cal_idx, test_idx)):
        raise ValueError("分组切分后各集合需要同时包含两类；请补充数据，不要改为随机逐行切分")
    model = lgb.train({"objective": "binary", "verbosity": -1, "num_leaves": 7, "min_data_in_leaf": 5,
                       "learning_rate": .05, "num_threads": 2, "seed": 42, "deterministic": True, "force_col_wise": True},
                      lgb.Dataset(X[train_idx], label=y[train_idx], feature_name=FEATURES), num_boost_round=80)
    def logits(index):
        probability = np.clip(model.predict(X[index]), 1e-9, 1-1e-9)
        return np.log(probability / (1-probability)).reshape(-1, 1)
    calibration = LogisticRegression().fit(logits(cal_idx), y[cal_idx])
    cal_prob = calibration.predict_proba(logits(cal_idx))[:, 1]
    # Choose maximal local retain coverage without missing a REVIEW in calibration.
    thresholds = [0.0, .05, .1, .15, .2, .3, .4]
    valid = [t for t in thresholds if not np.any((cal_prob <= t) & (y[cal_idx] == 1))]
    threshold = max(valid)
    test_prob = calibration.predict_proba(logits(test_idx))[:, 1]
    prediction = (test_prob > threshold).astype(int)
    report = {"features": FEATURES, "slope": float(calibration.coef_[0, 0]), "intercept": float(calibration.intercept_[0]),
              "retain_threshold": threshold, "label_scope": "human_verified_directory_advice_only",
              "split_groups": {name: sorted(set(groups[index])) for name, index in [("train", train_idx), ("calibration", cal_idx), ("test", test_idx)]},
              "counts": {"train": len(train_idx), "calibration": len(cal_idx), "test": len(test_idx)},
              "held_out": {"accuracy": float(accuracy_score(y[test_idx], prediction)),
                           "review_recall": float(recall_score(y[test_idx], prediction)),
                           "local_retain_fraction": float((prediction == 0).mean())},
              "note": "保留阈值只在校准集上选择；测试结果不代表零风险，也不授予清理权限"}
    output.mkdir(parents=True, exist_ok=True)
    model.save_model(str(output / "router.txt"))
    report["model_sha256"] = hashlib.sha256((output / "router.txt").read_bytes()).hexdigest()
    report["dataset_sha256"] = hashlib.sha256(json.dumps(records, sort_keys=True, ensure_ascii=False).encode()).hexdigest()
    report["calibration_method"] = "sigmoid_on_disjoint_project_groups"
    (output / "router.json").write_text(json.dumps(report, indent=2, ensure_ascii=False), encoding="utf-8")
    return report


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("dataset", type=Path)
    parser.add_argument("--output", type=Path, default=Path("models/workspace_router"))
    args = parser.parse_args()
    print(json.dumps(train(json.loads(args.dataset.read_text(encoding="utf-8")), args.output), ensure_ascii=False, indent=2))
