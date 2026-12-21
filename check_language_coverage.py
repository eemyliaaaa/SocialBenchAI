"""Summarise reviewed language coverage without claiming model accuracy."""
import argparse
from pathlib import Path
import pandas as pd
from sentiment_models import prepare_labeled_data


def main(argv=None):
    parser=argparse.ArgumentParser(description='Count reviewed sentiment examples by annotated language/dialect. This is coverage, not an accuracy evaluation.')
    parser.add_argument('dataset',type=Path,help='Approved-label CSV exported from Data Review')
    parser.add_argument('--confirm-human-reviewed',action='store_true',help='Required for datasets without review_status metadata')
    args=parser.parse_args(argv)
    try:
        frame=pd.read_csv(args.dataset)
        if 'review_status' not in frame and not args.confirm_human_reviewed:
            raise ValueError('Use an approved-label export, or explicitly confirm the labels were human-reviewed.')
        data,summary=prepare_labeled_data(frame)
    except (OSError,ValueError,pd.errors.ParserError) as error:
        parser.error(str(error))
    print('Reviewed language coverage (not model accuracy)')
    print('Retained rows:',len(data))
    print('Excluded synthetic rows:',summary['excluded_synthetic_rows'])
    print('Excluded unreviewed rows:',summary['excluded_unreviewed_rows'])
    if data.empty:
        print('No approved examples available. Review and approve real comments first.')
        return 0
    languages=data.get('language_or_dialect',pd.Series('',index=data.index)).fillna('').replace('','Not tagged')
    counts=pd.crosstab(languages,data['sentiment']).reindex(columns=['positive','negative','neutral'],fill_value=0)
    print(counts.to_string())
    print('Use native-language review, varied sources, balanced labels, and a separate near-duplicate-group holdout before reporting per-language accuracy.')
    return 0


if __name__=='__main__':
    raise SystemExit(main())
