"""Fit the deployment Logistic model and fold preprocessing into its portable coefficients."""
import mined_log_features_v2
import portable_classifier

WEIGHTS = {'all_context': 0.5, 'templates': 1.0, 'sequences': 0.5}


def fit(features, truths, config):
    import numpy as np
    from sklearn.feature_extraction import DictVectorizer
    from sklearn.linear_model import LogisticRegression
    from sklearn.preprocessing import MaxAbsScaler
    from threadpoolctl import threadpool_limits

    dictionary = DictVectorizer()
    x = dictionary.fit_transform(features)
    scaler = MaxAbsScaler()
    x = scaler.fit_transform(x)
    names = dictionary.get_feature_names_out().tolist()
    factors = np.array([WEIGHTS.get(name.split(':', 2)[1], 1.0) if name.startswith('mined2:') else 1.0
                        for name in names])
    x = x.multiply(factors).tocsr()
    rows = [(i, label, 1 / len(labels)) for i, labels in enumerate(truths) for label in labels]
    indices, labels, weights = zip(*rows)
    classifier = LogisticRegression(C=config['C'], class_weight=config['class_weight'],
                                    solver='lbfgs', max_iter=1200, tol=1e-4)
    with threadpool_limits(limits=1):
        classifier.fit(x[list(indices)], labels, sample_weight=weights)

    model = dict(schema_version=portable_classifier.VERSION, kind='logistic', view='all_context_v2',
                 classes=classifier.classes_.tolist(), feature_names=names,
                 coefficients=(classifier.coef_ * factors / scaler.scale_).tolist(),
                 intercept=classifier.intercept_.tolist(),
                 metadata=dict(feature_version=mined_log_features_v2.VERSION, view='all_context_v2',
                               family_weights=WEIGHTS, weights_folded_into_coefficients=True, config=config))
    scores = [portable_classifier.predict(model, v)['scores'] for v in features]
    np.testing.assert_allclose([[s[label] for label in model['classes']] for s in scores],
                               classifier.predict_proba(x), rtol=1e-10, atol=1e-12)
    return model
