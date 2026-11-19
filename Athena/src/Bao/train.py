#!/usr/bin/env python3
# -*- coding: utf-8 -*-
import argparse
import sys
import os
import numpy as np
import json
from time import time

sys.path.append('.')
sys.path.append('./src/Bao/BaoForPostgreSQL/bao_server')

from src.utils.dataset_utils import read_dataset
from src.Bao.BaoForPostgreSQL.bao_server.caro_utils import prepare_train_dataset, prepare_test_dataset
from src.Bao.BaoForPostgreSQL.bao_server import model

def main(args):
    if not args.eval:
        _, dataset = read_dataset(os.path.join('datasets', args.dataset))
        db, workload, plan_method = args.dataset.split('/')
    else:
        db, workload, plan_method = args.dataset.split('/')
        workload_sample = f'{workload}-sample'
        _, dataset = read_dataset(os.path.join('datasets', db, workload_sample, plan_method))
    model_dir = f'models/bao_on_{workload}_{plan_method}/'
    
        
    if not args.eval:
        x, y = prepare_train_dataset(dataset)
        reg = model.BaoRegression(have_cache_data=False, verbose=True)
        reg.fit(x, y)
        reg.save(model_dir)
    else:
        xs = prepare_test_dataset(dataset)
        print(len(xs))
        reg = model.BaoRegression(have_cache_data=False, verbose=True)
        reg.load(args.model_path)
        selected_plan_idxes = []
        total = 0
        for x in xs:
            pred, t = reg.predict(x)
            total += t
            selected_plan_idxes.append(int(np.argmin(pred)))
        print(total)
        result_dir = f'results/{db}/{workload}/{plan_method}/'
        os.makedirs(result_dir, exist_ok=True)
        with open(f'{result_dir}Bao.json', 'w+') as f:
            json.dump(selected_plan_idxes, f)

if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument('--dataset', type=str, default='imdb/JOB/Bao')
    parser.add_argument('--model_path', type=str, default='models/JOB')
    parser.add_argument('--eval', default=False, action=argparse.BooleanOptionalAction)
    args = parser.parse_args()
    
    main(args)
