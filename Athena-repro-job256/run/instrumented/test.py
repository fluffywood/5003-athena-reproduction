#!/usr/bin/env python3
# -*- coding: utf-8 -*-

import argparse
import json
import math
import os
import random
import re
import sys
from time import time, perf_counter
from reproduce import OUTPUT, write_json

import numpy as np
import torch
import torch.nn.functional as F
from torch.utils.data import Dataset, DataLoader
from tqdm import tqdm

sys.path.append('.')
from src.Athena.athena import Athena
from src.utils.dataset_utils import read_dataset
from src.utils.db_utils import DBConn
from src.utils.sampler_utils import PairwiseSampler, QuerySampler

class PlanDataset(Dataset):
    def __init__(self, dataset: list[list[dict]], model: Athena):
        plans = [plan for query in dataset for plan in query]
        self.model = model
        self.samples = model.transform(plans)

    def __len__(self):
        return len(self.samples)

    def __getitem__(self, idx):
        return self.samples[idx]

def tailr_loss_with_logits(input: torch.Tensor, target: torch.Tensor, weight: torch.Tensor|None = None, gamma: float = 0.1):
    pos = -torch.log(gamma + (1 - gamma) * torch.sigmoid(input))
    neg = -torch.log(gamma + (1 - gamma) * (1 - torch.sigmoid(input)))
    if weight is not None:
        return torch.sum(weight * (target * pos + (1 - target) * neg)) / (1 - gamma)
    else:
        return torch.mean(target * pos + (1 - target) * neg) / (1 - gamma)

def test_impl(model, test_dataloader, topk):
    model.model.cuda()
    model.model.eval()
    selected = []
    overhead = 0
    ranking_records = []
    previous = perf_counter()
    for trees, cost_label, weights in tqdm(test_dataloader):
        ready = perf_counter()
        start = time()
        cost = model.model(trees.to('cuda'))
        end = time()
        overhead += end - start
        pred = cost.view(-1)
        if topk == 1:
            argmin_pred = torch.argmin(pred)
            selected.append(argmin_pred.item())
        else:
            _, sorted_indices = pred.sort()
            argmin_pred = sorted_indices[0]
            selected.append(sorted_indices[:topk].tolist())
        complete = perf_counter()
        ranking_records.append({'index': len(ranking_records), 'batch_preparation_ms': (ready - previous) * 1000, 'ranking_ms': (complete - ready) * 1000, 'selected_index': selected[-1]})
        previous = complete
    write_json(OUTPUT / 'ranking-per-query.json', ranking_records)
    print(overhead)
    return selected

def test(model_path, database, dataset, topk, use_lstm=False, cnn_type="new", state_fuse="weighted"):
    if type(dataset) == str:
        dataset_path = os.path.join('datasets', dataset)
        names, test_queries = read_dataset(dataset_path)
    else:
        test_queries = dataset
    with DBConn(database) as db:
        db_info = db.get_db_info()
    model = Athena(db_info.table_map, use_lstm=use_lstm, cnn_type=cnn_type, state_fuse=state_fuse)
    model.load(model_path)
    print(model.num_params())
    test_dataset = PlanDataset(test_queries, model)
    test_sampler = QuerySampler(test_queries)
    test_dataloader = DataLoader(test_dataset, batch_sampler=test_sampler, collate_fn=model._transform_samples)
    return test_impl(model, test_dataloader, topk)

def main(args: argparse.Namespace):
    dataset_regex = re.compile(r'([a-zA-Z0-9_-]+)/([a-zA-Z0-9_-]+)/([a-zA-Z0-9_-]+)')
    model_regex = re.compile(r'([a-zA-Z0-9_-]+)/([a-zA-Z0-9_-]+)/([a-zA-Z0-9_-]+)/([a-zA-Z0-9_-]+)/([a-zA-Z0-9_-]+)/([a-zA-Z0-9_-]+)/([a-zA-Z0-9_.-]+)')
    _, model, _, _, _,_ , _ = model_regex.match(args.model).groups()
    database, workload, method = dataset_regex.match(args.dataset).groups()
    results = test(args.model, database, args.dataset, args.topk)
    result_path = f'results/{database}/{workload}/{method}/Athena.json'
    
    os.makedirs(os.path.dirname(result_path), exist_ok=True)
    with open(result_path, 'w') as f:
        json.dump(results, f)

if __name__ == '__main__':
    parser = argparse.ArgumentParser()
    parser.add_argument('--model', type=str, default='')
    parser.add_argument('--dataset', type=str, default='')
    parser.add_argument('--topk', type=int, default=1)
    args = parser.parse_args()
    main(args)