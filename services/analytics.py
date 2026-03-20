"""
Data analytics and visualization module for interactive charts and analysis.
"""
import json
import pandas as pd
import plotly.graph_objects as go
import plotly.express as px
from plotly.subplots import make_subplots


def get_summary_statistics(headers, rows):
    """
    Generate summary statistics for numeric columns.
    
    Args:
        headers: List of column names
        rows: List of data rows
    
    Returns:
        Dict with numeric column statistics (count, mean, std, min, max)
    """
    df = pd.DataFrame(rows, columns=headers)
    
    stats = {}
    numeric_cols = df.select_dtypes(include=['number']).columns.tolist()
    
    for col in numeric_cols:
        col_data = pd.to_numeric(df[col], errors='coerce').dropna()
        if len(col_data) > 0:
            stats[col] = {
                'count': int(col_data.count()),
                'mean': float(col_data.mean()),
                'std': float(col_data.std()),
                'min': float(col_data.min()),
                'max': float(col_data.max()),
                'median': float(col_data.median())
            }
    
    return stats


def get_categorical_analysis(headers, rows, column_name, top_n=10):
    """
    Analyze categorical data and return top values.
    
    Args:
        headers: List of column names
        rows: List of data rows
        column_name: Column to analyze
        top_n: Number of top values to return
    
    Returns:
        Dict with category counts
    """
    df = pd.DataFrame(rows, columns=headers)
    
    if column_name not in df.columns:
        return {}
    
    value_counts = df[column_name].value_counts().head(top_n)
    return {str(k): int(v) for k, v in value_counts.items()}


def get_numeric_distribution(headers, rows, column_name, bins=20):
    """
    Generate histogram data for numeric column distribution.
    
    Args:
        headers: List of column names
        rows: List of data rows
        column_name: Column to analyze
        bins: Number of histogram bins
    
    Returns:
        Plotly histogram chart JSON
    """
    df = pd.DataFrame(rows, columns=headers)
    
    if column_name not in df.columns:
        return None
    
    col_data = pd.to_numeric(df[column_name], errors='coerce').dropna()
    
    fig = px.histogram(
        col_data,
        nbins=bins,
        title=f'Distribution of {column_name}',
        labels={'value': column_name, 'count': 'Frequency'},
        template='plotly_white'
    )
    fig.update_traces(marker=dict(color='#1f77b4', opacity=0.7))
    
    return fig.to_json()


def get_correlation_heatmap(headers, rows):
    """
    Generate correlation matrix heatmap for numeric columns.
    
    Args:
        headers: List of column names
        rows: List of data rows
    
    Returns:
        Plotly heatmap chart JSON
    """
    df = pd.DataFrame(rows, columns=headers)
    
    # Select only numeric columns
    numeric_df = df.select_dtypes(include=['number'])
    
    if numeric_df.empty or len(numeric_df.columns) < 2:
        return None
    
    # Limit to top 15 numeric columns to avoid overwhelming heatmap
    if len(numeric_df.columns) > 15:
        numeric_df = numeric_df.iloc[:, :15]
    
    corr_matrix = numeric_df.corr()
    
    fig = go.Figure(data=go.Heatmap(
        z=corr_matrix.values,
        x=corr_matrix.columns,
        y=corr_matrix.columns,
        colorscale='RdBu',
        zmid=0,
        text=corr_matrix.values.round(2),
        texttemplate='%{text:.2f}',
        textfont={"size": 10},
        colorbar=dict(title="Correlation")
    ))
    
    fig.update_layout(
        title='Correlation Matrix Heatmap',
        xaxis_title='Features',
        yaxis_title='Features',
        width=900,
        height=800,
        template='plotly_white'
    )
    
    return fig.to_json()


def get_top_categories_animated_chart(headers, rows, column_name, top_n=10):
    """
    Generate animated bar chart for top categorical values.
    
    Args:
        headers: List of column names
        rows: List of data rows
        column_name: Column to analyze
        top_n: Number of top values
    
    Returns:
        Plotly animated bar chart JSON
    """
    df = pd.DataFrame(rows, columns=headers)
    
    if column_name not in df.columns:
        return None
    
    value_counts = df[column_name].value_counts().head(top_n).sort_values()
    
    fig = go.Figure(data=[
        go.Bar(
            y=value_counts.index,
            x=value_counts.values,
            orientation='h',
            marker=dict(color=value_counts.values, colorscale='Viridis'),
            text=value_counts.values,
            textposition='auto'
        )
    ])
    
    fig.update_layout(
        title=f'Top {top_n} {column_name}s',
        xaxis_title='Count',
        yaxis_title=column_name,
        height=500,
        template='plotly_white',
        showlegend=False,
        hovermode='closest'
    )
    
    return fig.to_json()


def get_numeric_comparison_chart(headers, rows, numeric_col, category_col):
    """
    Generate box plot comparing numeric values across categories.
    
    Args:
        headers: List of column names
        rows: List of data rows
        numeric_col: Numeric column to plot
        category_col: Category column for grouping
    
    Returns:
        Plotly box plot JSON
    """
    df = pd.DataFrame(rows, columns=headers)
    
    if numeric_col not in df.columns or category_col not in df.columns:
        return None
    
    df[numeric_col] = pd.to_numeric(df[numeric_col], errors='coerce')
    df_clean = df.dropna(subset=[numeric_col])
    
    fig = px.box(
        df_clean,
        x=category_col,
        y=numeric_col,
        title=f'{numeric_col} by {category_col}',
        template='plotly_white'
    )
    
    fig.update_layout(height=500, hovermode='closest')
    
    return fig.to_json()


def get_overview_metrics(headers, rows):
    """
    Get quick overview metrics.
    
    Args:
        headers: List of column names
        rows: List of data rows
    
    Returns:
        Dict with overview metrics
    """
    df = pd.DataFrame(rows, columns=headers)
    
    return {
        'total_rows': len(df),
        'total_columns': len(df.columns),
        'numeric_columns': len(df.select_dtypes(include=['number']).columns),
        'categorical_columns': len(df.select_dtypes(include=['object']).columns),
        'missing_values': int(df.isnull().sum().sum())
    }


def get_pie_chart(headers, rows, column_name, top_n=8):
    """
    Generate pie chart for categorical distribution.
    
    Args:
        headers: List of column names
        rows: List of data rows
        column_name: Column to analyze
        top_n: Number of top categories (rest grouped as "Other")
    
    Returns:
        Plotly pie chart JSON
    """
    df = pd.DataFrame(rows, columns=headers)
    
    if column_name not in df.columns:
        return None
    
    value_counts = df[column_name].value_counts()
    
    # Group small categories as "Other"
    if len(value_counts) > top_n:
        top_values = value_counts.head(top_n)
        other_sum = value_counts[top_n:].sum()
        value_counts = pd.concat([top_values, pd.Series({'Other': other_sum})])
    
    fig = go.Figure(data=[go.Pie(
        labels=value_counts.index,
        values=value_counts.values,
        text=value_counts.values,
        textposition='inside',
        textinfo='label+percent',
        hovertemplate='<b>%{label}</b><br>Count: %{value}<br>Percentage: %{percent}<extra></extra>'
    )])
    
    fig.update_layout(
        title=f'{column_name} Distribution',
        height=500,
        template='plotly_white',
        font=dict(size=12)
    )
    
    return fig.to_json()


def get_multi_series_line_chart(headers, rows, numeric_cols=None, limit_to=50):
    """
    Generate line chart for numeric columns over row index.
    
    Args:
        headers: List of column names
        rows: List of data rows
        numeric_cols: Specific numeric columns to plot (None = auto-select top 3)
        limit_to: Max rows to display (for performance)
    
    Returns:
        Plotly line chart JSON
    """
    df = pd.DataFrame(rows[:limit_to], columns=headers)
    
    numeric_df = df.select_dtypes(include=['number'])
    
    if numeric_df.empty:
        return None
    
    # Select top numeric columns if not specified
    if numeric_cols is None:
        numeric_cols = numeric_df.columns.tolist()[:5]
    
    # Filter to available columns
    numeric_cols = [col for col in numeric_cols if col in numeric_df.columns]
    
    fig = go.Figure()
    
    for col in numeric_cols:
        col_data = pd.to_numeric(df[col], errors='coerce')
        fig.add_trace(go.Scatter(
            y=col_data,
            name=col,
            mode='lines+markers',
            hovertemplate=f'<b>{col}</b><br>Value: %{{y:.2f}}<extra></extra>'
        ))
    
    fig.update_layout(
        title='Numeric Columns Trend',
        xaxis_title='Row Index',
        yaxis_title='Value',
        height=500,
        template='plotly_white',
        hovermode='x unified'
    )
    
    return fig.to_json()
