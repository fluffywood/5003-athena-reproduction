#!/usr/bin/env python3
# -*- coding: utf-8 -*-

import sys
import os
import argparse
import json
import itertools
import random
import psycopg2
from tqdm import tqdm

sys.path.append('.')
from src.utils.db_utils import DBConn
from src.utils.workload_utils import read_workload
from src.utils.plan_utils import UniquePlan
from src.Kepler.kepler.kepler.training_data_collection_pipeline import pg_generate_plan_candidates, query_utils, pg_plan_hint_extractor, pg_perturb_plan_cardinalities
from src.utils.dataset_utils import read_dataset

def catch_plan_struc(plan):
    struc = plan['Node Type'] if plan['Node Type'] in ['Nested Loop', 'Merge Join', 'Hash Join', 'Index Scan', 'Seq Scan', 'Bitmap Heap Scan'] else ''
    if 'Alias' in plan:
        struc += f' {plan["Alias"]} '
    if 'Plans' in plan:
        for subplan in plan['Plans']:
            struc += catch_plan_struc(subplan)
    return struc

def generate_kepler_plans(query, db, max_query_number, with_scan_hints):
    # kepler configuration
    cardinality_multipliers  = [.1, 1, 10]
    
    # generate cardinality multipliers
    default_plan = db.get_plan(query)
    row_counts_by_joined_tables = pg_plan_hint_extractor.extract_row_counts(default_plan['Plan'])
    multipliers_generator = list(itertools.product(*([cardinality_multipliers] * len(row_counts_by_joined_tables))))
    
    # ramdonly select limited number of multipliers (two times as many as JOP plans)
    if max_query_number > len(multipliers_generator):
        random_indices = range(len(cardinality_multipliers) ** len(row_counts_by_joined_tables))
    else:
        random_indices = random.sample(range(len(cardinality_multipliers) ** len(row_counts_by_joined_tables)), max_query_number)
    random_multipliers = [multipliers_generator[index] for index in random_indices]
    
    # generate row hints with random multipliers
    rows_hints = [pg_perturb_plan_cardinalities._generate_rows_hint(row_counts_by_joined_tables, multiplier) for multiplier in random_multipliers]
    
    # generate full hints list
    full_hints_list = ['']
    full_hints_set = set()
    full_hints_set.add(pg_plan_hint_extractor._extract_plan_hints(default_plan['Plan'], with_scan_hints))
    for i in tqdm(range(len(rows_hints))):
        row_hint_query = f'/*+ {rows_hints[i]} */ {query}'
        plan = db.get_plan(row_hint_query)
        full_hints = pg_plan_hint_extractor._extract_plan_hints(plan['Plan'], with_scan_hints)
        if full_hints not in full_hints_set:
            full_hints_list.append(full_hints)
            full_hints_set.add(full_hints)
        
        # check wether full hint plan and row hint plan have the same plan structure
        full_hint_query = f'{full_hints} {query}'
        full_hint_plan = db.get_plan(full_hint_query)
        # with open('row_hint_plan.json', 'w') as f:
        #     json.dump(plan, f, indent=4)
        # with open('full_hint_plan.json', 'w') as f:
        #     json.dump(full_hint_plan, f, indent=4)
        struc1 = catch_plan_struc(plan['Plan'])
        struc2 = catch_plan_struc(full_hint_plan['Plan'])
        if struc1 != struc2:
            print(f"plan {i}: Plan structure not equal: \n{struc1} vs \n{struc2}")
            print(rows_hints[i])
            print(full_hints)
            exit(0)
    
    # return full hints list
    return full_hints_list
    
def main(args: argparse.Namespace):
    names, queries = read_workload(args.workload)
    dataset_path = f'datasets/{args.database}/{args.workload}/Kepler'
    if not os.path.exists(dataset_path):
        os.makedirs(dataset_path)
    names_path = os.path.join(dataset_path, 'names.json')
    with open(names_path, 'w') as f:
        json.dump(names, f)
    # load JOP plans, and set the plan number of JOP as the limit to Kepler plans
    JOP_dataset_path = f'datasets/{args.database}/{args.workload}/JOP'
    JOP_names, JOP_candidate_plans = read_dataset(JOP_dataset_path)
    assert JOP_names == names
    with DBConn(args.database) as db:
        db.prewarm()
        for query_idx, (name, query) in enumerate(zip(names, queries)):
            if query_idx < args.query_begin or query_idx >= args.query_end:
                continue
            timeout = 0
            samples = []
            print(f"Generate plans of {name}, query {query_idx}.")
            # generate Kepler plans
            full_hints_list = generate_kepler_plans(query, db, len(JOP_candidate_plans[query_idx])*2, args.with_scan_hints)
            full_hints_list = full_hints_list[:len(JOP_candidate_plans[query_idx])] if len(JOP_candidate_plans[query_idx]) < len(full_hints_list) else full_hints_list
            for i in tqdm(range(len(full_hints_list))):
                query = f'/*+ {full_hints_list[i]} */ {query}'
                if not args.generate_candidate_plans:
                    try:
                        db.get_result(query, timeout=timeout)
                        sample = db.get_result(query, timeout=timeout)
                        if timeout == 0:
                            timeout = 4 * sample['Execution Time']
                            if timeout >= 240000:
                                timeout = max(sample['Execution Time'], 240000)
                            elif timeout <= 5000:
                                timeout = 5000
                    except psycopg2.errors.QueryCanceled:
                        db.rollback()
                        sample = db.get_plan(query)
                    samples.append(sample)
                else:
                    sample = db.get_plan(query)
                    samples.append(sample)
            query_path = os.path.join(dataset_path, f'query_{query_idx:04d}.json')
            with open(query_path, 'w') as f:
                json.dump(samples, f)
            hint_path = os.path.join(dataset_path, f'option_{query_idx:04d}.json')
            with open(hint_path, 'w') as f:
                json.dump(full_hints_list, f)

if __name__ == '__main__':
    parser = argparse.ArgumentParser()
    parser.add_argument('--database', type=str, default='imdb')
    parser.add_argument('--workload', type=str, default='JOB')
    parser.add_argument('--query_begin', type=int, default=0)
    parser.add_argument('--query_end', type=int, default=10000)
    parser.add_argument('--generate_candidate_plans', action='store_true', help='generate candidate plans instead of execution results')
    parser.add_argument('--with_scan_hints', action='store_true', help='generate kepler plan hint with scan hints')
    args = parser.parse_args()
    main(args)