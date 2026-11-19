#!/usr/bin/env python3
# -*- coding: utf-8 -*-

import argparse
import json
import os
import re
import sys
from time import time

import numpy as np
import torch
import torch.nn.functional as F
from torch.utils.data import Dataset, DataLoader
from tqdm import tqdm

from lero import Lero

sys.path.append('.')
from src.utils.dataset_utils import read_dataset
from src.utils.db_utils import DBConn
from src.utils.sampler_utils import QuerySampler
from src.utils.path_utils import get_stem

class PlanDataset(Dataset):
    def __init__(self, dataset: list[list[dict]], model: Lero):
        plans = [plan for query in tqdm(dataset) for plan in query]
        self.model = model
        self.samples = model.transform(plans)

    def __len__(self):
        return len(self.samples)

    def __getitem__(self, idx):
        return self.samples[idx]

def test(model, dataloader):
    model.model.cuda()
    model.model.eval()
    preds = []
    total = 0
    for trees, _, _ in tqdm(dataloader):
        start = time()
        cost = model.model(trees)
        stop = time()
        total += stop - start
        pred = cost.view(-1)
        preds.append(pred.detach().cpu().numpy())
    print(total)
    preds = np.concatenate(preds)
    return preds

def group_by_dataset(costs: np.ndarray, dataset: list[list[dict]]):
    dataset_costs = []
    idx = 0
    for query in dataset:
        dataset_costs.append(costs[idx:idx+len(query)])
        idx += len(query)
    return dataset_costs

def best_preds(costs: list[np.ndarray]) -> list[int]:
    return [np.argmin(cost).item() for cost in costs]

def main(args: argparse.Namespace):
    dataset_regex = re.compile(r'([a-zA-Z0-9_-]+)/([a-zA-Z0-9_-]+)/([a-zA-Z0-9_-]+)')
    database, workload, _ = dataset_regex.match(args.dataset).groups()

    # read dataset
    dataset_path = os.path.join('datasets', args.dataset)
    _, dataset = read_dataset(dataset_path)

    # read db info
    with DBConn(database) as db:
        db_info = db.get_db_info()

    # create model
    model = Lero(db_info.table_map)
    model.load(args.model)
    print(model.num_params())

    test_dataset = PlanDataset(dataset, model)
    query_sampler = QuerySampler(dataset)
    dataloader = DataLoader(test_dataset, batch_sampler=query_sampler, collate_fn=model._transform_samples)
    results = test(model, dataloader)
    results = group_by_dataset(results, dataset)
    results = best_preds(results)
    result_dir = os.path.join('results', args.dataset)
    os.makedirs(result_dir, exist_ok=True)
    if args.leroexp:
        result_path = os.path.join(result_dir, f'Lero+.json')
    else:
        result_path = os.path.join(result_dir, f'Lero.json')
    with open(result_path, 'w') as f:
        json.dump(results, f)

if __name__ == '__main__':
    parser = argparse.ArgumentParser()
    parser.add_argument('--dataset', type=str, default='imdb/JOB-sample/JOP')
    parser.add_argument('--batch_size', type=int, default=64)
    parser.add_argument('--model', type=str, default='lero.pth')
    parser.add_argument('--leroexp', action="store_true")
    args = parser.parse_args()
    main(args)